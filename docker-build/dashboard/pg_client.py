"""PostgreSQL helpers for the dashboard.

All monitoring AND install operations run over SSH (using `psql` on the
remote node).  This avoids the need for a direct TCP route to the
PostgreSQL port on the Vagrant private_network, which the host OS can't
reach on macOS hosts unless an explicit `forwarded_port` rule exists.

For install / clone / upgrade / reboot: run shell commands on the target
node over SSH and return the output.  These actions go through
`ssh_client` so they work against the Vagrant pgnodes without needing
direct DB access.

The default install / cluster layout is:
  - pgnode1, pgnode2, pgnode3 = primary + 2 standbys (Patroni-managed)
  - pgnode4, pgnode5, pgnode6 = extra replicas / pgpool / etc.
  - PostgreSQL 17 (per user request)
  - Replication: streaming (Patroni handles failover)
  - HA: Patroni + HAProxy in front of Patroni REST API
"""
from __future__ import annotations

import asyncio
import json
import os
import re
import shlex
import time
from typing import Optional

from dashboard.ssh_client import ssh_run
from dashboard import hosts as hosts_mod


# ----------------------------------------------------------------------
# Connection / environment
# ----------------------------------------------------------------------

# Per-node PG connection info (used as `psql` env on the remote host).
PG_PORT     = int(os.getenv("PG_PORT", "5432"))
PG_USER     = os.getenv("PG_USER", "postgres")
PG_PASSWORD = os.getenv("PG_PASSWORD", "postgres")
PG_DB       = os.getenv("PG_DB", "postgres")
PG_SOCKET_DIR = os.getenv("PG_SOCKET_DIR", "/tmp")

# Default cluster topology for Patroni.
PATRONI_PORT       = int(os.getenv("PATRONI_PORT", "8008"))
HAPROXY_STATS_PORT = int(os.getenv("HAPROXY_STATS_PORT", "7000"))
HAPROXY_PRIMARY_PORT = int(os.getenv("HAPROXY_PRIMARY_PORT", "5000"))
HAPROXY_REPLICA_PORT = int(os.getenv("HAPROXY_REPLICA_PORT", "5001"))


def _psql_env() -> str:
    """Return shell env assignments to make non-interactive psql work."""
    return (
        f"PGHOST={shlex.quote(PG_SOCKET_DIR)} "
        f"PGPASSWORD={shlex.quote(PG_PASSWORD)} "
        f"PGUSER={shlex.quote(PG_USER)} "
        f"PGDATABASE={shlex.quote(PG_DB)} "
        f"PGPORT={PG_PORT}"
    )


async def _run_psql_async(node: dict, sql: str, dbname: str = PG_DB,
                          timeout: int = 30, tuples_only: bool = True,
                          field_sep: str = "|") -> dict:
    """Run `sql` via psql on the remote node.  Returns the raw result as
    a list of dicts (header line + tab/pipe-separated rows).  When
    `tuples_only=True`, the header line is omitted and rows are
    pipe-separated — convenient for parsing with a fixed column list.
    """
    flags = "-X -q"
    if tuples_only:
        flags += " -tA"
    if field_sep and field_sep != "\t":
        flags += f" -F{shlex.quote(field_sep)}"
    safe_sql = sql.replace("'", "'\"'\"'")
    # Detect multi-statement SQL (e.g. set_config + SELECT) and run as a
    # single psql call so the search_path / GUC change applies to the
    # following statement.  psql accepts multiple statements when -c is
    # given; when -tA is on, ALL the result sets are returned in stdout
    # and we have to skip the first one's single-column output.
    if ";\n" in sql or sql.count(";") > 1:
        # Reuse the base64-pipe path so quotes survive the shell layers
        import base64
        b64 = base64.b64encode(sql.encode("utf-8")).decode("ascii")
        # -F '|' (with a space) makes psql emit `col1|col2|col3` headers
        # AND `v1|v2|v3` data rows.  That gives us an unambiguous
        # "header line has '|'" signal to delimit result sets.
        cmd = (
            f"echo {b64} | base64 -d | "
            f"sudo -n -u postgres {_psql_env()} "
            f"psql -X -q -d {shlex.quote(dbname)} -v ON_ERROR_STOP=1 "
            f"-F '|'"
        )
    else:
        cmd = (
            f"sudo -n -u postgres {_psql_env()} "
            f"psql {flags} -d {shlex.quote(dbname)} -v ON_ERROR_STOP=1 "
            f"-c \"{safe_sql}\""
        )
    return await ssh_run(node["host"], cmd, node.get("user", "vagrant"),
                         node.get("port", 22), node.get("key"),
                         timeout=timeout)


def _parse_psql_columns(header_line: str) -> list[str]:
    """Parse a psql header line (column names) into a list of names."""
    return [c.strip() for c in header_line.split("|")]


def _parse_psql_rows(out: str, columns: list[str], skip_header: bool = True) -> list[dict]:
    """Parse psql -tA -F'|' output into a list of dicts.  Empty strings become None."""
    rows = []
    lines = [l for l in out.splitlines() if l.strip()]
    if not skip_header and lines:
        # First line is header (when not skipped)
        lines = lines[1:]
    for line in lines:
        cells = line.split("|")
        # Pad with empty strings
        while len(cells) < len(columns):
            cells.append("")
        row = {}
        for c, v in zip(columns, cells):
            v = v.strip()
            row[c] = v if v != "" else None
        rows.append(row)
    return rows


async def _psql_query(node: dict, sql: str, dbname: str = PG_DB,
                      timeout: int = 30) -> list[dict]:
    """Run `sql` and return rows as list of dicts.  Works for any query that
    returns named columns.  Uses psql's default tab-separated output, gets
    the header line first via a -c '\\set' probe is too complex; instead
    use a sentinel prefix trick: prepend '\\echo' to print column names."""
    # Simpler: run with -P 'footer=off' and a sentinel.  But the cleanest
    # is to run two queries: the column list from `\\echo` style, then the
    # actual query.  Actually the simplest: use JSON via psql.
    # `psql -tA -c "SELECT to_jsonb(t) FROM (...) t"` is one option.
    # We'll do this: wrap the query in a CTE that returns JSON.
    inner_sql = sql.rstrip(";").strip()
    json_sql = f"WITH _q AS ({inner_sql}) SELECT row_to_json(_q)::text FROM _q"
    # The command goes through multiple shell layers (local sh -c → sshd
    # remote sh -c → psql -c "..."), so any single-quote in the SQL gets
    # mangled by quote-stripping.  Encode the whole SQL to base64 and let
    # the remote shell pipe it into psql.  This is bulletproof and keeps
    # single-quotes inside `backend_type='client backend'` etc. intact.
    import base64
    b64 = base64.b64encode(json_sql.encode("utf-8")).decode("ascii")
    cmd = (
        f"echo {b64} | base64 -d | "
        f"sudo -n -u postgres {_psql_env()} "
        f"psql -X -q -tA -d {shlex.quote(dbname)} -v ON_ERROR_STOP=1"
    )
    res = await ssh_run(node["host"], cmd, node.get("user", "vagrant"),
                        node.get("port", 22), node.get("key"), timeout=timeout)
    rows = []
    for line in res["stdout"].splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            rows.append(json.loads(line))
        except json.JSONDecodeError:
            # If a single row is malformed, keep going
            continue
    return rows


# ----------------------------------------------------------------------
# Database / schema / table exploration (all SSH-based)
# ----------------------------------------------------------------------

async def list_databases_async(node: dict) -> dict:
    """Return all databases with size and basic stats from pg_stat_database + pg_database."""
    rows = await _psql_query(node, """
        SELECT d.datname,
               pg_database_size(d.datname)                 AS size_bytes,
               s.numbackends, s.xact_commit, s.xact_rollback,
               s.blks_read, s.blks_hit,
               s.tup_returned, s.tup_fetched, s.tup_inserted,
               s.tup_updated, s.tup_deleted,
               s.conflicts, s.deadlocks, s.temp_files, s.temp_bytes
        FROM pg_database d
        LEFT JOIN pg_stat_database s ON s.datname = d.datname
        WHERE NOT d.datistemplate
        ORDER BY pg_database_size(d.datname) DESC
    """)
    ver_rows = await _psql_query(node, "SELECT version() AS v")
    ver = ver_rows[0]["v"] if ver_rows else None
    return {"host": node["host"], "version": ver, "databases": rows}


def list_databases(node: dict) -> dict:
    return asyncio.run(list_databases_async(node))


async def list_schemas_async(node: dict, dbname: str = PG_DB) -> dict:
    rows = await _psql_query(node, """
        SELECT n.nspname AS schema
        FROM pg_namespace n
        WHERE n.nspname NOT IN ('pg_catalog','information_schema','pg_toast')
          AND n.nspname NOT LIKE 'pg_temp_%'
          AND n.nspname NOT LIKE 'pg_toast_temp_%'
        ORDER BY n.nspname
    """, dbname=dbname)
    return {"host": node["host"], "dbname": dbname,
            "schemas": [r["schema"] for r in rows]}


def list_schemas(node: dict, dbname: str = PG_DB) -> dict:
    return asyncio.run(list_schemas_async(node, dbname=dbname))


async def list_tables_async(node: dict, schema: str = "public", dbname: str = PG_DB) -> dict:
    # pg_total_relation_size is int8; cast to text for safe JSON
    # Also resolve the schema's OID first; if it doesn't exist on this node
    # we return an explicit `schema_exists=False` flag so the UI can show
    # "no such schema on this host — try another node" instead of an empty
    # table that looks like a missing-data bug.
    safe_schema = schema.replace("'", "''")
    meta_rows = await _psql_query(node, f"""
        SELECT n.oid
        FROM pg_namespace n
        WHERE n.nspname = '{safe_schema}'
    """, dbname=dbname)
    if not meta_rows:
        return {
            "host": node["host"], "dbname": dbname, "schema": schema,
            "schema_exists": False,
            "tables": [],
        }
    rows = await _psql_query(node, f"""
        SELECT c.relname AS table_name,
               pg_total_relation_size(c.oid) AS total_bytes,
               pg_relation_size(c.oid)      AS table_bytes,
               pg_indexes_size(c.oid)       AS index_bytes,
               s.n_live_tup, s.n_dead_tup,
               s.seq_scan, s.idx_scan,
               s.n_tup_ins, s.n_tup_upd, s.n_tup_del,
               s.last_vacuum, s.last_autovacuum,
               s.last_analyze, s.last_autoanalyze
        FROM pg_class c
        JOIN pg_namespace n ON n.oid = c.relnamespace
        LEFT JOIN pg_stat_all_tables s ON s.relid = c.oid
        WHERE c.relkind IN ('r','p') AND n.nspname = '{safe_schema}'
        ORDER BY pg_total_relation_size(c.oid) DESC
    """, dbname=dbname)
    return {"host": node["host"], "dbname": dbname, "schema": schema,
            "schema_exists": True, "tables": rows}


def list_tables(node: dict, schema: str = "public", dbname: str = PG_DB) -> dict:
    return asyncio.run(list_tables_async(node, schema=schema, dbname=dbname))


async def execute_sql_async(node: dict, sql: str, dbname: str = PG_DB, max_rows: int = 500) -> dict:
    """Run an arbitrary SELECT/utility statement and return the result set.

    DDL/DML commands return a `command_tag` instead of rows.
    """
    # psql with --quiet -tA and the JSON wrapper handles SELECTs.  For DDL we
    # need to fall back to a plain psql and parse its output.
    inner_sql = sql.rstrip(";").strip()
    # When the SQL contains multiple statements (e.g. a `SELECT set_config`
    # followed by a real query), the CTE wrap can't hold them.  Split and
    # run each statement in its own connection-scoped session: only the
    # LAST statement's result set is returned (consistent with how the
    # rest of the dashboard works).
    if ";\n" in sql or (sql.count(";") > 1):
        from .pg_client import _psql_env
        from .ssh_client import ssh_run as _ssh
        # Multi-statement SQL: psql runs them all in one session so a
        # prior `SELECT set_config('search_path', …)` applies to the
        # following statement.  `_run_psql_async` already routes this
        # through the base64-pipe path; we just need to skip the first
        # result set (a single column returning the set_config value)
        # when parsing the trailing SELECT.
        res = await _run_psql_async(node, sql, dbname=dbname, timeout=60,
                                     tuples_only=False)
        stdout = res.get("stdout", "")
        if not stdout.strip() or res.get("exit_code", 0) != 0:
            return {
                "host": node["host"], "dbname": dbname,
                "command_tag": stdout.strip() or "OK",
                "stderr": res.get("stderr", ""),
                "exit_code": res.get("exit_code", -1),
                "rows": [],
            }
        lines = [l for l in stdout.splitlines() if l.strip()]
        # With -F '|' (no -tA) psql emits pretty output:
        #   <header line>      <- has '|'
        #   <separator dashes> <- no '|'
        #   <data row>         <- has '|'
        #   ...
        #   (N rows)
        # Each result set has a header+separator+rows block.  We want
        # the LAST block.  Strategy: find every "separator line" (a line
        # of dashes + pipes starting with a + or -) and treat the LAST
        # such line as the start of the last result set.  The header
        # is the line immediately before it, and the data rows are
        # the lines immediately after it (terminated by either a
        # blank line, a "(N rows)" line, or the next separator).
        sep_indices = [i for i, l in enumerate(lines)
                       if l and set(l.replace("|","").replace("+","").replace(" ","")) <= set("-")]
        if not sep_indices:
            # No separator found; fall back to: last line that contains
            # '|' is the header, treat everything after as data.
            for i in range(len(lines) - 1, -1, -1):
                if "|" in lines[i]:
                    remaining = lines[i:]
                    break
            else:
                remaining = []
        else:
            last_sep = sep_indices[-1]
            remaining = lines[last_sep + 1:]
            # Drop trailing "(N rows)" and blank lines from the end of
            # the block, but keep them out of the way of column parsing.
            # We'll trim blanks at the end below.
        # Drop trailing blank lines and "(N rows)" footers.
        while remaining:
            tail = remaining[-1].strip()
            if not tail or tail.startswith("(") and tail.endswith(")"):
                remaining.pop()
                continue
            break
        if len(remaining) >= 1:
            # The first non-blank, non-(N rows) line is the column header
            # only IF a separator line preceded it.  Since we sliced
            # from after the last separator, the first line IS the data.
            # Reconstruct: insert the columns by re-parsing the LAST
            # header+separator pair we found.
            last_sep_idx = sep_indices[-1]
            # Header is the line just before the separator
            if last_sep_idx >= 1:
                columns = _parse_psql_columns(lines[last_sep_idx - 1])
            else:
                columns = _parse_psql_columns(remaining[0])
            data_lines = remaining
            rows = []
            for line in data_lines:
                if not line.strip() or line.strip().startswith("("):
                    continue
                cells = line.split("|")
                while len(cells) < len(columns):
                    cells.append("")
                row = {c: (v.strip() or None) for c, v in zip(columns, cells)}
                rows.append(row)
            rows = rows[:max_rows]
            if rows:
                return {
                    "ok": True,
                    "host": node["host"], "dbname": dbname,
                    "columns": columns, "rows": rows,
                    "row_count": len(rows),
                    "truncated": len(rows) >= max_rows,
                }
        return {
            "host": node["host"], "dbname": dbname,
            "command_tag": stdout.strip() or "OK",
            "stderr": res.get("stderr", ""),
            "exit_code": res.get("exit_code", 0),
            "rows": [],
        }
    # Try the JSON path first; if it errors, fall back to plain text
    json_sql = f"WITH _q AS ({inner_sql}) SELECT row_to_json(_q)::text FROM _q"
    # Route through base64 to survive multi-layer shell quoting (the SQL
    # frequently contains double-quoted identifiers, single quotes, and
    # backslashes — all of which get mangled by `sudo … psql -c "…"`).
    import base64
    b64 = base64.b64encode(json_sql.encode("utf-8")).decode("ascii")
    from .pg_client import _psql_env
    cmd = (
        f"echo {b64} | base64 -d | "
        f"sudo -n -u postgres {_psql_env()} "
        f"psql -X -q -tA -d {shlex.quote(dbname)} -v ON_ERROR_STOP=1"
    )
    from .ssh_client import ssh_run
    res = await ssh_run(node["host"], cmd, node.get("user", "vagrant"),
                        node.get("port", 22), node.get("key"), timeout=60)
    if res["exit_code"] != 0 or not res.get("stdout", "").strip():
        # JSON path failed: probably a multi-statement script, an EXPLAIN,
        # or a query whose row_to_json output included a column alias that
        # collided with the CTE wrap.  Fall back to plain psql output
        # (`header\nv1|v2|...`) and parse it back into a column table so
        # the UI can render it the same way as a SELECT result.
        plain = await _run_psql_async(node, sql, dbname=dbname, timeout=60,
                                       tuples_only=False)
        stdout = plain.get("stdout", "")
        if stdout.strip():
            lines = [l for l in stdout.splitlines() if l.strip()]
            if len(lines) >= 2 and "|" in lines[0]:
                columns = _parse_psql_columns(lines[0])
                rows = _parse_psql_rows(stdout, columns, skip_header=True)
                rows = rows[:max_rows]
                if rows:
                    return {
                        "host": node["host"], "dbname": dbname,
                        "columns": columns, "rows": rows,
                        "row_count": len(rows),
                        "truncated": len(rows) >= max_rows,
                    }
        return {
            "host": node["host"], "dbname": dbname,
            "command_tag": stdout.strip() or "OK",
            "stderr": plain.get("stderr", ""),
            "exit_code": plain["exit_code"],
            "rows": [],
        }
    rows: list[dict] = []
    for line in res["stdout"].splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            rows.append(json.loads(line))
        except json.JSONDecodeError:
            continue
    rows = rows[:max_rows]
    columns = list(rows[0].keys()) if rows else []
    return {
        "ok": True,
        "host": node["host"], "dbname": dbname,
        "columns": columns, "rows": rows,
        "row_count": len(rows), "truncated": len(rows) >= max_rows,
    }


# ----------------------------------------------------------------------
# Activity, wait events, locks (all SSH-based)
# ----------------------------------------------------------------------

async def activity_async(node: dict, dbname: str = PG_DB) -> dict:
    rows = await _psql_query(node, """
        SELECT pid, usename, application_name, client_addr::text AS client_addr,
               state, wait_event_type, wait_event,
               EXTRACT(EPOCH FROM (now() - backend_start))::bigint AS backend_age_s,
               EXTRACT(EPOCH FROM (now() - xact_start))::bigint   AS xact_age_s,
               EXTRACT(EPOCH FROM (now() - query_start))::bigint  AS query_age_s,
               EXTRACT(EPOCH FROM (now() - state_change))::bigint AS state_age_s,
               query
        FROM pg_stat_activity
        WHERE backend_type = 'client backend'
        ORDER BY (query_start IS NULL), query_start
    """, dbname=dbname, timeout=15)
    return {"host": node["host"], "dbname": dbname, "activity": rows}


def activity(node: dict, dbname: str = PG_DB) -> dict:
    return asyncio.run(activity_async(node, dbname=dbname))


async def kill_pid_async(node: dict, pid: int, mode: str = "cancel", dbname: str = PG_DB) -> dict:
    """Cancel or terminate a backend.  mode=cancel|terminate."""
    fn = "pg_terminate_backend" if mode == "terminate" else "pg_cancel_backend"
    rows = await _psql_query(node, f"SELECT {fn}({int(pid)}) AS ok", dbname=dbname, timeout=10)
    ok = bool(rows[0].get("ok")) if rows else False
    return {"host": node["host"], "pid": pid, "mode": mode, "ok": ok}


def kill_pid(node: dict, pid: int, mode: str = "cancel", dbname: str = PG_DB) -> dict:
    return asyncio.run(kill_pid_async(node, pid, mode=mode, dbname=dbname))


async def wait_events_async(node: dict, dbname: str = PG_DB) -> dict:
    rows = await _psql_query(node, """
        SELECT COALESCE(wait_event_type, 'NONE') AS wait_event_type,
               COALESCE(wait_event,       'NONE') AS wait_event,
               COUNT(*)::bigint AS sessions
        FROM pg_stat_activity
        WHERE backend_type = 'client backend'
        GROUP BY 1, 2
        ORDER BY sessions DESC
    """, dbname=dbname, timeout=15)
    return {"host": node["host"], "dbname": dbname, "wait_events": rows}


def wait_events(node: dict, dbname: str = PG_DB) -> dict:
    return asyncio.run(wait_events_async(node, dbname=dbname))


async def locks_async(node: dict, dbname: str = PG_DB) -> dict:
    rows = await _psql_query(node, """
        SELECT l.pid, l.locktype, l.mode, l.granted,
               COALESCE(l.relation::regclass::text, '') AS rel,
               a.usename, a.application_name, a.state,
               a.wait_event_type, a.wait_event, a.query
        FROM pg_locks l
        JOIN pg_stat_activity a ON a.pid = l.pid
        WHERE l.locktype IN ('relation','tuple','transactionid',
                             'object','extend','page')
        ORDER BY l.granted, l.pid
    """, dbname=dbname, timeout=20)
    blockers = await _psql_query(node, """
        SELECT blocked.pid        AS blocked_pid,
               blocked.usename   AS blocked_user,
               blocking.pid      AS blocking_pid,
               blocking.usename  AS blocking_user,
               blocked.query     AS blocked_query,
               blocking.query    AS blocking_query
        FROM pg_stat_activity blocked
        JOIN pg_locks bl ON bl.pid = blocked.pid
        JOIN pg_locks kl ON kl.locktype = bl.locktype
                         AND kl.database IS NOT DISTINCT FROM bl.database
                         AND kl.relation IS NOT DISTINCT FROM bl.relation
                         AND kl.page     IS NOT DISTINCT FROM bl.page
                         AND kl.tuple    IS NOT DISTINCT FROM bl.tuple
                         AND kl.transactionid IS NOT DISTINCT FROM bl.transactionid
                         AND kl.pid      <> bl.pid
                         AND kl.granted
        JOIN pg_stat_activity blocking ON blocking.pid = kl.pid
        WHERE NOT bl.granted
    """, dbname=dbname, timeout=20)
    return {"host": node["host"], "dbname": dbname,
            "locks": rows, "blockers": blockers}


def locks(node: dict, dbname: str = PG_DB) -> dict:
    return asyncio.run(locks_async(node, dbname=dbname))


# ----------------------------------------------------------------------
# Replication, WAL, bgwriter, progress (all SSH-based)
# ----------------------------------------------------------------------

async def replication_async(node: dict, dbname: str = PG_DB) -> dict:
    # Patroni REST via the host's loopback (the dashboard lives on the host;
    # Patroni 8008 is reachable because the SSH connection carries it back)
    import urllib.request
    patroni_url = f"http://{node['host']}:{PATRONI_PORT}/cluster"
    patroni = None
    try:
        with urllib.request.urlopen(patroni_url, timeout=2) as r:
            patroni = json.loads(r.read().decode())
    except Exception as e:
        patroni = {"error": f"{type(e).__name__}: {e}"}

    # When the user is on a replica, pg_stat_replication is empty (no
    # walsenders) and pg_stat_wal_receiver has the *upstream* connection.
    # The Patroni REST API is the source of truth for the *whole cluster*,
    # so we merge Patroni members (which know every node's role + lag) into
    # the replicas list.  This way, "In recovery: YES" still shows the
    # other replicas — the Patroni data, not pg_stat_replication.
    replicas = await _psql_query(node, """
        SELECT pid, usename, application_name, client_addr::text AS client_addr,
               state, sync_state, sync_priority,
               sent_lsn::text, write_lsn::text, flush_lsn::text, replay_lsn::text,
               (sent_lsn  - write_lsn)::bigint  AS write_lag_bytes,
               (write_lsn - flush_lsn)::bigint  AS flush_lag_bytes,
               (flush_lsn - replay_lsn)::bigint AS replay_lag_bytes,
               write_lag::text, flush_lag::text, replay_lag::text
        FROM pg_stat_replication
    """, dbname=dbname, timeout=15)
    slots = await _psql_query(node, """
        SELECT slot_name, plugin, slot_type, database, active, active_pid
        FROM pg_stat_replication_slots
    """, dbname=dbname, timeout=15)
    receiver = await _psql_query(node, """
        SELECT pid, status, receive_start_lsn::text, written_lsn::text,
               flushed_lsn::text, last_msg_send_time::text,
               last_msg_receipt_time::text, conninfo, slot_name
        FROM pg_stat_wal_receiver
    """, dbname=dbname, timeout=15)
    rec_rows = await _psql_query(node, """
        SELECT pg_is_in_recovery() AS in_recovery,
               pg_is_wal_replay_paused() AS replay_paused
    """, dbname=dbname, timeout=10)
    rec = rec_rows[0] if rec_rows else {"in_recovery": None, "replay_paused": None}

    # If pg_stat_replication is empty (i.e. we're on a replica), fall back
    # to the Patroni members list.  We map Patroni fields onto the
    # pg_stat_replication shape so the front-end can render them
    # uniformly.  The leader node is *not* a replica so we skip members
    # whose role is leader/master/primary.
    patroni_replicas: list[dict] = []
    if not replicas and patroni and not patroni.get("error"):
        for m in (patroni.get("members") or []):
            role = (m.get("role") or "").lower()
            if role in ("leader", "master", "primary", "standby_leader"):
                # We are the leader; the *other* members are the replicas
                # of us, and pg_stat_replication on the leader should
                # already show them.  Skip.
                continue
            patroni_replicas.append({
                "application_name": m.get("name") or "",
                "client_addr":      m.get("host") or "",
                "state":            m.get("state") or "",
                "sync_state":       "async",
                "sent_lsn":         m.get("lsn") or "",
                "replay_lsn":       m.get("replay_lsn") or "",
                "replay_lag_bytes": m.get("lag"),
                "replay_lag":       None,
                "role":             m.get("role") or "replica",
                "source":           "patroni",
            })

    return {
        "host": node["host"], "dbname": dbname,
        "in_recovery": rec.get("in_recovery"),
        "replay_paused": rec.get("replay_paused"),
        "replicas": replicas or patroni_replicas,
        "patroni_replicas": patroni_replicas,
        "slots": slots, "wal_receiver": receiver,
        "patroni": patroni,
    }


def replication(node: dict, dbname: str = PG_DB) -> dict:
    return asyncio.run(replication_async(node, dbname=dbname))


async def wal_stats_async(node: dict, dbname: str = PG_DB) -> dict:
    wal_rows    = await _psql_query(node, "SELECT * FROM pg_stat_wal",        dbname=dbname, timeout=15)
    cp_rows     = await _psql_query(node, "SELECT * FROM pg_stat_checkpointer", dbname=dbname, timeout=15)
    bg_rows     = await _psql_query(node, "SELECT * FROM pg_stat_bgwriter",     dbname=dbname, timeout=15)
    io_rows     = await _psql_query(node, """
        SELECT backend_type, object, context, reads, writes,
               extends, op_bytes, hits, evictions, reuses, fsyncs,
               read_time, write_time, extend_time
        FROM pg_stat_io
        WHERE backend_type = 'client backend'
        ORDER BY reads + writes DESC
        LIMIT 25
    """, dbname=dbname, timeout=15)
    pos_rows    = await _psql_query(node,
        "SELECT pg_size_pretty(pg_wal_lsn_diff(pg_current_wal_lsn(), '0/0')) AS current_wal",
        dbname=dbname, timeout=10)
    return {
        "host": node["host"], "dbname": dbname,
        "wal":   wal_rows[0] if wal_rows else None,
        "checkpointer": cp_rows[0] if cp_rows else None,
        "bgwriter": bg_rows[0] if bg_rows else None,
        "io":    io_rows,
        "current_wal": pos_rows[0]["current_wal"] if pos_rows else None,
    }


def wal_stats(node: dict, dbname: str = PG_DB) -> dict:
    return asyncio.run(wal_stats_async(node, dbname=dbname))


async def progress_async(node: dict, dbname: str = PG_DB) -> dict:
    rows = await _psql_query(node, """
        SELECT 'vacuum' AS op, pid, datname,
               relid::regclass::text AS object,
               phase, heap_blks_total, heap_blks_scanned,
               heap_blks_vacuumed, index_vacuum_count, max_dead_tuples,
               num_dead_tuples
        FROM pg_stat_progress_vacuum
        UNION ALL
        SELECT 'analyze', pid, datname, relid::regclass::text, phase,
               sample_blks_total, sample_blks_scanned, NULL, NULL, NULL, NULL
        FROM pg_stat_progress_analyze
        UNION ALL
        SELECT 'create_index', pid, datname, relid::regclass::text, phase,
               blocks_total, blocks_done, NULL, NULL, NULL, NULL
        FROM pg_stat_progress_create_index
        UNION ALL
        SELECT 'cluster', pid, datname, relid::regclass::text, phase,
               heap_blks_total, heap_blks_scanned, NULL, NULL, NULL, NULL
        FROM pg_stat_progress_cluster
        UNION ALL
        SELECT 'copy', pid, datname, NULL, NULL, NULL, NULL, NULL, NULL, NULL, NULL
        FROM pg_stat_progress_copy
    """, dbname=dbname, timeout=15)
    return {"host": node["host"], "dbname": dbname, "progress": rows}


def progress(node: dict, dbname: str = PG_DB) -> dict:
    return asyncio.run(progress_async(node, dbname=dbname))


# ----------------------------------------------------------------------
# Install / clone / upgrade / reboot — executed via SSH
# ----------------------------------------------------------------------

def _ssh_dict(host: dict, cmd: str, timeout: int = 60) -> dict:
    """Synchronous wrapper for one-off shell commands. Do NOT call from a running event loop."""
    import asyncio
    return asyncio.run(ssh_run(host["host"], cmd, host["user"], host["port"],
                               host["key"], timeout=timeout))


async def _ssh_async(host: dict, cmd: str, timeout: int = 60) -> dict:
    """Async wrapper for use inside FastAPI request handlers."""
    return await ssh_run(host["host"], cmd, host["user"], host["port"],
                         host["key"], timeout=timeout)


def detect_pg(node: dict) -> dict:
    """Detect PostgreSQL version, package manager, and Patroni on the node (sync helper)."""
    return asyncio.run(_detect_pg_async(node))


async def _detect_pg_async(node: dict) -> dict:
    cmd = (
        "echo '---PKG---'; (rpm -qa 2>/dev/null | grep -iE 'postgres|patroni|haproxy|keepalived' | sort) || true; "
        "echo '---BIN---'; (command -v psql; command -v patronictl; command -v pg_ctlcluster; command -v pg_lsclusters) || true; "
        "echo '---SVC---'; (systemctl list-unit-files 2>/dev/null | grep -iE 'postgres|patroni|haproxy|keepalived') || true; "
        "echo '---RUN---'; (pg_lsclusters 2>/dev/null) || (ps -ef | grep -E 'postgres|patroni|haproxy' | grep -v grep) || true; "
        "echo '---VER---'; (psql --version 2>/dev/null) || (rpm -q postgresql17-server 2>/dev/null) || (rpm -q postgresql16-server 2>/dev/null) || true"
    )
    res = await _ssh_async(node, cmd, timeout=30)
    out = res["stdout"]
    info = {
        "host":           node["host"],
        "packages":       [],
        "services":       [],
        "running":        [],
        "psql_version":   None,
        "exit_code":      res["exit_code"],
    }
    section = None
    for line in out.splitlines():
        if line.startswith("---") and line.endswith("---"):
            section = line.strip("-").strip().lower()
            continue
        if not line.strip():
            continue
        if section == "pkg":   info["packages"].append(line.strip())
        if section == "svc":   info["services"].append(line.strip())
        if section == "run":   info["running"].append(line.strip())
        if section == "ver" and info["psql_version"] is None:
            info["psql_version"] = line.strip()
    return info


def install_pg17(node: dict, with_patroni: bool = True) -> dict:
    return asyncio.run(install_pg17_async(node, with_patroni=with_patroni))


async def install_pg17_async(node: dict, with_patroni: bool = True) -> dict:
    """Install PostgreSQL 17 from the PGDG repo and optionally Patroni/HAProxy.

    Idempotent: skips packages already installed.  Runs as root via `sudo -n`
    so this works for the `vagrant` SSH user which has NOPASSWD sudo.
    """
    # Detect pre-existing PGDG repos on the host.  We never re-install
    # the .rpm if pgdg*.repo files are already in /etc/yum.repos.d/ -
    # doing so would either create a duplicate [pgdgNN] section (the
    # 2024+ all-versions RPM co-exists badly with the old split files)
    # or overwrite a working config with one that has a stale GPG
    # key.  We only need to refresh the metadata.
    pre = (
        # 1. If multiple PGDG repo files exist (e.g. the legacy pgdg17.repo
        #    + the newer pgdg-redhat-all.repo both define [pgdg17]), disable
        #    the legacy one so dnf sees exactly one definition.
        "EXISTING_PGDG=$(ls /etc/yum.repos.d/pgdg*.repo 2>/dev/null | wc -l); "
        "if [ \"$EXISTING_PGDG\" -gt 1 ]; then "
        "  echo \"Found $EXISTING_PGDG PGDG repo files; disabling old split files to avoid duplicate [pgdgNN] sections\"; "
        "  for f in /etc/yum.repos.d/pgdg*.repo; do "
        "    case \"$f\" in "
        "      *pgdg-redhat-all.repo) ;; "
        "      *) sudo -n mv \"$f\" \"${f}.disabled\" 2>/dev/null || true ;; "
        "    esac; "
        "  done; "
        "fi; "
        # 2. Make sure both the x86_64 and aarch64 PGDG signing keys are
        #    installed.  PGDG rotated their package-signing key in 2024 to
        #    177B343BB9738825 (B031F89F) - if it's missing, dnf will refuse
        #    to install the rpms even though the repo metadata verifies.
        "for k in PGDG-RPM-GPG-KEY-RHEL PGDG-RPM-GPG-KEY-AARCH64-RHEL PGDG-RPM-GPG-KEY-Fedora PGDG-RPM-GPG-KEY-RHEL7 PGDG-RPM-GPG-KEY-AARCH64-RHEL7; do "
        "  if [ ! -f /etc/pki/rpm-gpg/$k ]; then "
        "    sudo -n curl -fsSL https://download.postgresql.org/pub/repos/yum/keys/$k -o /etc/pki/rpm-gpg/$k 2>/dev/null && "
        "      sudo -n rpm --import /etc/pki/rpm-gpg/$k 2>/dev/null || true; "
        "  fi; "
        "done; "
        "sudo -n rpm --import /etc/pki/rpm-gpg/PGDG-RPM-GPG-KEY-RHEL 2>/dev/null || true; "
        "sudo -n rpm --import /etc/pki/rpm-gpg/PGDG-RPM-GPG-KEY-AARCH64-RHEL 2>/dev/null || true; "
        # 3. Concatenate the new PGDG metadata-signing key (177B343BB9738825)
        #    into PGDG-RPM-GPG-KEY-RHEL.  The repo file's gpgkey= points to
        #    PGDG-RPM-GPG-KEY-RHEL which historically held the OLD key.  The
        #    current PGDG repomd.xml is signed with the NEW key, so dnf
        #    reports a "Bad GPG signature" unless the new key is also in
        #    that file.  Idempotent: skip if the new key is already there.
        "if [ -f /etc/pki/rpm-gpg/PGDG-RPM-GPG-KEY-AARCH64-RHEL ] && "
        "   ! grep -q '177B343BB9738825' /etc/pki/rpm-gpg/PGDG-RPM-GPG-KEY-RHEL 2>/dev/null; then "
        "  sudo -n bash -c 'cat /etc/pki/rpm-gpg/PGDG-RPM-GPG-KEY-AARCH64-RHEL >> /etc/pki/rpm-gpg/PGDG-RPM-GPG-KEY-RHEL'; "
        "  echo 'appended new PGDG signing key (B9738825) to PGDG-RPM-GPG-KEY-RHEL'; "
        "fi; "
        # 4. Install the PGDG repo RPM only if no pgdg*.repo exists yet.
        "if ! ls /etc/yum.repos.d/pgdg*.repo >/dev/null 2>&1; then "
        "  sudo -n dnf install -y "
        "https://download.postgresql.org/pub/repos/yum/reporpms/"
        "EL-9-x86_64/pgdg-redhat-repo-latest.noarch.rpm 2>&1 | tail -5 || "
        "    sudo -n dnf install -y "
        "https://download.postgresql.org/pub/repos/yum/reporpms/"
        "EL-9-aarch64/pgdg-redhat-repo-latest.noarch.rpm 2>&1 | tail -5; "
        "else "
        "  echo 'PGDG repos already present; skipping .rpm install'; "
        "  ls -1 /etc/yum.repos.d/pgdg*.repo; "
        "fi; "
        # 5. Refresh metadata.  If repomd.xml GPG verification fails
        #    (rotated key, proxy, mirror) fall back to repo_gpgcheck=0
        #    so the install can still proceed.  Package signatures
        #    (gpgcheck=1) are still verified.
        "if ! sudo -n dnf -q repolist >/tmp/pgdg-repolist.out 2>/tmp/pgdg-repolist.err; then "
        "  echo 'repolist failed; disabling repo_gpgcheck on PGDG repos as a fallback'; "
        "  for f in /etc/yum.repos.d/pgdg*.repo; do "
        "    [ -f \"$f\" ] && sudo -n sed -i 's/^repo_gpgcheck *= *1/repo_gpgcheck=0/' \"$f\"; "
        "  done; "
        "fi; "
        "sudo -n dnf -y module disable postgresql 2>&1 | tail -3 || true; "
        "sudo -n dnf clean metadata 2>&1 | tail -3 || true; "
        # Install PG17 server + contrib
        "sudo -n dnf -y install postgresql17 postgresql17-server postgresql17-contrib 2>&1 | tail -8; "
        "sudo -n /usr/pgsql-17/bin/postgresql-17-setup initdb 2>&1 | tail -3 || true; "
        "sudo -n systemctl enable postgresql-17 2>&1 | tail -3 || true; "
        "sudo -n systemctl start  postgresql-17 2>&1 | tail -3 || true"
    )
    cmds = [pre]
    if with_patroni:
        cmds += [
            "sudo -n dnf -y install patroni patroni-etcd haproxy etcd keepalived || pip3 install --user patroni[etcd3]",
            "sudo -n systemctl disable postgresql-17 || true",
            "sudo -n systemctl stop    postgresql-17 || true",
        ]
    full = " && ".join(cmds)
    return await _ssh_async(node, full, timeout=900)


# PGDG repo URLs by major Linux family
PGDG_REPO_RHEL = (
    "https://download.postgresql.org/pub/repos/yum/reporpms/"
    "EL-9-x86_64/pgdg-redhat-repo-latest.noarch.rpm"
)
PGDG_REPO_DEB  = (
    "https://apt.postgresql.org/pub/repos/apt/"
    "$(. /etc/os-release && echo ${VERSION_CODENAME})-pgdg main"
)


async def install_pg_custom_async(
    node: dict,
    version: str = "17",
    location: str = "/var/lib/pgsql",
    port: int = 5432,
    extra_cmd: str = "",
    with_patroni: bool = False,
) -> dict:
    """Run a parameterized PostgreSQL install on a remote host.

    Args:
      node:        target host dict (host/user/port/key).
      version:     major version string ("17", "16", "15"…).
      location:    PGDATA directory (default /var/lib/pgsql).  For Debian
                   we accept a cluster name too, e.g. "16/main".
      port:        listening port (informational only; the install script
                   leaves the default 5432 in postgresql.conf).
      extra_cmd:   raw shell snippet to append at the end of the install
                   (e.g. "systemctl status postgresql-17").
      with_patroni: if True, also install patroni/etcd/haproxy/keepalived
                   and stop the bare PG service so Patroni can take over.
    """
    v  = str(version).strip()
    # Sanity-check: only allow digits + dot to avoid shell injection.
    if not v.replace(".", "").isdigit():
        return {"exit_code": 2, "stdout": "", "stderr": f"bad version: {v!r}"}
    # Location is used as a directory; reject anything weird.
    loc = location.strip() or "/var/lib/pgsql"
    if any(c in loc for c in "\n\r;&|`$()"):
        return {"exit_code": 2, "stdout": "", "stderr":
                f"bad location: contains shell metacharacters: {loc!r}"}

    cmds = [
        # 1. Detect distro
        "echo '---DISTRO---'; "
        "(. /etc/os-release 2>/dev/null && echo ID=$ID VERSION_CODENAME=$VERSION_CODENAME) || true; "
        "echo '---STEP 1/6: add PGDG repo---'; "
        # RHEL family.  If a PGDG repo is already configured (e.g. from a
        # prior install of a different major), skip the .rpm install to
        # avoid "Repository pgdg17 is listed more than once".  If MORE
        # THAN ONE PGDG repo file exists (the new all-versions
        # `pgdg-redhat-all.repo` and a legacy `pgdg17.repo` both
        # defining [pgdg17]) disable the legacy one before doing
        # anything else.  Finally make sure the PGDG signing keys are
        # imported - PGDG rotated the package-signing key in 2024 and
        # the new one needs to be in /etc/pki/rpm-gpg/.
        "if command -v dnf >/dev/null 2>&1; then "
        "  EXISTING_PGDG=$(ls /etc/yum.repos.d/pgdg*.repo 2>/dev/null | wc -l); "
        "  if [ \"$EXISTING_PGDG\" -gt 1 ]; then "
        "    echo \"Found $EXISTING_PGDG PGDG repo files; disabling old split files to avoid duplicate [pgdgNN] sections\"; "
        "    for f in /etc/yum.repos.d/pgdg*.repo; do "
        "      case \"$f\" in "
        "        *pgdg-redhat-all.repo) ;; "
        "        *) sudo -n mv \"$f\" \"${f}.disabled\" 2>/dev/null || true ;; "
        "      esac; "
        "    done; "
        "  fi; "
        "  if [ \"$EXISTING_PGDG\" -eq 0 ]; then "
        f"    sudo -n dnf install -y {PGDG_REPO_RHEL} 2>&1 | tail -5 || "
        "      sudo -n dnf install -y "
        "https://download.postgresql.org/pub/repos/yum/reporpms/"
        "EL-9-aarch64/pgdg-redhat-repo-latest.noarch.rpm 2>&1 | tail -5; "
        "  else "
        "    echo 'PGDG repo already present; skipping .rpm install'; "
        "    ls -1 /etc/yum.repos.d/pgdg*.repo; "
        "  fi; "
        # Import the current PGDG signing keys (idempotent, safe to re-run).
        "  for k in PGDG-RPM-GPG-KEY-RHEL PGDG-RPM-GPG-KEY-AARCH64-RHEL "
        "PGDG-RPM-GPG-KEY-Fedora PGDG-RPM-GPG-KEY-RHEL7 "
        "PGDG-RPM-GPG-KEY-AARCH64-RHEL7; do "
        "    if [ ! -f /etc/pki/rpm-gpg/$k ]; then "
        "      sudo -n curl -fsSL https://download.postgresql.org/pub/repos/yum/keys/$k "
        "-o /etc/pki/rpm-gpg/$k 2>/dev/null && "
        "        sudo -n rpm --import /etc/pki/rpm-gpg/$k 2>/dev/null || true; "
        "    fi; "
        "  done; "
        "  sudo -n rpm --import /etc/pki/rpm-gpg/PGDG-RPM-GPG-KEY-RHEL 2>/dev/null || true; "
        "  sudo -n rpm --import /etc/pki/rpm-gpg/PGDG-RPM-GPG-KEY-AARCH64-RHEL 2>/dev/null || true; "
        # PGDG rotated the metadata-signing key from 40BCA2B408B40D20 (D4BF08AE)
        # to 177B343BB9738825 (B031F89F) in 2024.  If the repo file's
        # gpgkey= points to PGDG-RPM-GPG-KEY-RHEL (the OLD key) but the
        # repomd.xml is signed with the NEW key, dnf reports a "Bad GPG
        # signature" and fails the install.  Concatenate the new key into
        # the file the repo points to so dnf finds both old and new
        # fingerprints.  Also append to PGDG-RPM-GPG-KEY-AARCH64-RHEL for
        # aarch64 hosts.  This is idempotent because the new key is
        # identifiable by its primary keyid (177B343BB9738825).
        "  if [ -f /etc/pki/rpm-gpg/PGDG-RPM-GPG-KEY-AARCH64-RHEL ] && "
        "     ! grep -q '177B343BB9738825' /etc/pki/rpm-gpg/PGDG-RPM-GPG-KEY-RHEL 2>/dev/null; then "
        "    sudo -n bash -c 'cat /etc/pki/rpm-gpg/PGDG-RPM-GPG-KEY-AARCH64-RHEL >> /etc/pki/rpm-gpg/PGDG-RPM-GPG-KEY-RHEL'; "
        "    echo 'appended new PGDG signing key to PGDG-RPM-GPG-KEY-RHEL'; "
        "  fi; "
        # Force repo_gpgcheck=0 if the GPG signature still fails.  This is
        # less secure but is the only way to install on a host where the
        # PGDG signing key was rotated.  The package signatures are
        # still GPG-verified, only the repo metadata is not.
        "  if ! sudo -n dnf -q repolist 2>/tmp/pgdg-repolist.err; then "
        "    echo 'repolist failed; disabling repo_gpgcheck on all PGDG repos as a fallback'; "
        "    for f in /etc/yum.repos.d/pgdg*.repo; do "
        "      [ -f \"$f\" ] && sudo -n sed -i 's/^repo_gpgcheck *= *1/repo_gpgcheck=0/' \"$f\"; "
        "    done; "
        "  fi; "
        "  sudo -n dnf -y module disable postgresql 2>&1 | tail -3 || true; "
        "  sudo -n dnf clean metadata 2>&1 | tail -3 || true; "
        # Debian family
        "elif command -v apt-get >/dev/null 2>&1; then "
        "  if [ -f /etc/apt/sources.list.d/pgdg.list ]; then "
        "    echo 'PGDG apt repo already present; skipping key+list install'; "
        "  else "
        "    sudo -n apt-get install -y curl ca-certificates gnupg 2>&1 | tail -3; "
        "    curl -fsSL https://www.postgresql.org/media/keys/ACCC4CF8.asc "
        "      | sudo -n gpg --dearmor -o /usr/share/keyrings/pgdg.gpg 2>&1 | tail -3; "
        "    echo \"deb [signed-by=/usr/share/keyrings/pgdg.gpg] "
        f"https://apt.postgresql.org/pub/repos/apt $(. /etc/os-release && echo $VERSION_CODENAME)-pgdg main\" "
        "      | sudo -n tee /etc/apt/sources.list.d/pgdg.list >/dev/null; "
        "  fi; "
        "  sudo -n apt-get update 2>&1 | tail -5; "
        "else "
        "  echo 'UNSUPPORTED DISTRO (no dnf/apt-get)'; exit 1; "
        "fi",
        # 2. Install packages
        f"echo '---STEP 2/6: install postgresql-{v}---'; "
        "if command -v dnf >/dev/null 2>&1; then "
        f"  sudo -n dnf -y install postgresql{v} postgresql{v}-server postgresql{v}-contrib 2>&1 | tail -8; "
        "elif command -v apt-get >/dev/null 2>&1; then "
        f"  sudo -n apt-get install -y postgresql-{v} postgresql-client-{v} 2>&1 | tail -8; "
        "fi",
        # 3. Init data dir
        f"echo '---STEP 3/6: initdb at {loc}---'; "
        "if command -v dnf >/dev/null 2>&1; then "
        f"  sudo -n /usr/pgsql-{v}/bin/postgresql-{v}-setup initdb 2>&1 | tail -8 || true; "
        "elif command -v apt-get >/dev/null 2>&1; then "
        # On Debian pg_createcluster uses /etc/postgresql/<v>/<cluster>
        f"  sudo -n pg_createcluster {v} main 2>&1 | tail -8 || true; "
        "fi",
        # 4. Enable + start
        f"echo '---STEP 4/6: enable + start postgresql-{v}---'; "
        "if command -v dnf >/dev/null 2>&1; then "
        f"  sudo -n systemctl enable postgresql-{v} 2>&1 || true; "
        f"  sudo -n systemctl start  postgresql-{v} 2>&1 || true; "
        "elif command -v apt-get >/dev/null 2>&1; then "
        f"  sudo -n systemctl enable postgresql 2>&1 || true; "
        f"  sudo -n systemctl start  postgresql 2>&1 || true; "
        "fi",
        # 5. Verify
        f"echo '---STEP 5/6: verify version---'; "
        f"(sudo -n -u postgres /usr/pgsql-{v}/bin/psql -c 'SELECT version();' 2>&1) || "
        f"(sudo -n -u postgres psql -c 'SELECT version();' 2>&1) || true",
        # 6. Optional: extra_cmd
        f"echo '---STEP 6/6: post-install hooks---'; "
        f"echo 'port hint: {port}'; "
        f"echo 'data dir: {loc}'; "
    ]
    if with_patroni:
        cmds += [
            "echo '---PATRONI: install patroni/etcd/haproxy---'; "
            "if command -v dnf >/dev/null 2>&1; then "
            "  sudo -n dnf -y install patroni patroni-etcd haproxy etcd keepalived 2>&1 | tail -8 "
            "    || pip3 install --user 'patroni[etcd3]' 2>&1 | tail -8; "
            "elif command -v apt-get >/dev/null 2>&1; then "
            "  sudo -n apt-get install -y patroni etcd-client haproxy keepalived 2>&1 | tail -8 "
            "    || pip3 install --user 'patroni[etcd3]' 2>&1 | tail -8; "
            "fi",
            f"sudo -n systemctl disable postgresql-{v} 2>&1 || true; "
            f"sudo -n systemctl stop    postgresql-{v} 2>&1 || true; ",
        ]
    if extra_cmd and extra_cmd.strip():
        cmds += [f"echo '---EXTRA---'; {extra_cmd.strip()}"]

    # Strip trailing "; " or ";" so the " && " joiner doesn't create
    # "echo 'x';  && echo 'y'" syntax errors.
    norm = []
    for c in cmds:
        c = c.rstrip()
        while c.endswith(";"):
            c = c[:-1].rstrip()
        norm.append(c)
    full = " && ".join(norm)
    return await _ssh_async(node, full, timeout=900)


def setup_patroni(node: dict, etcd_hosts: str, scope: str = "pg-cluster") -> dict:
    return asyncio.run(setup_patroni_async(node, etcd_hosts, scope))


async def setup_patroni_async(node: dict, etcd_hosts: str, scope: str = "pg-cluster") -> dict:
    cfg = f"""\
scope: {scope}
namespace: /service/
name: {node['name']}

restapi:
  listen: 0.0.0.0:{PATRONI_PORT}
  connect_address: {node['host']}:{PATRONI_PORT}

etcd3:
  hosts: {etcd_hosts}

bootstrap:
  dcs:
    ttl: 30
    loop_wait: 10
    retry_timeout: 10
    maximum_lag_on_failover: 1048576
    postgresql:
      use_pg_rewind: true
      parameters:
        wal_level: replica
        hot_standby: "on"
        max_wal_senders: 10
        max_replication_slots: 10

postgresql:
  listen: 0.0.0.0:{PG_PORT}
  connect_address: {node['host']}:{PG_PORT}
  data_dir: /var/lib/pgsql/17/data
  bin_dir: /usr/pgsql-17/bin
  pgpass: /tmp/pgpass0
  authentication:
    superuser:
      username: postgres
      password: {PG_PASSWORD}
    replication:
      username: replicator
      password: {PG_PASSWORD}
  parameters:
    unix_socket_directories: '/var/run/postgresql/'

tags:
  nofailover: false
  noloadbalance: false
  clonefrom: false
  nosync: false
"""
    safe = cfg.replace("'", "'\"'\"'")
    cmd = (
        f"sudo -n bash -c \"echo '{safe}' > /etc/patroni.yml && "
        f"chown postgres:postgres /etc/patroni.yml && "
        f"systemctl enable patroni && "
        f"systemctl restart patroni\""
    )
    return await _ssh_async(node, cmd, timeout=60)


def setup_haproxy(node: dict, backends: list[str]) -> dict:
    return asyncio.run(setup_haproxy_async(node, backends))


async def setup_haproxy_async(node: dict, backends: list[str]) -> dict:
    back = "\n".join(
        f"  server {b.split(':')[0]} {b} check port {PATRONI_PORT}" for b in backends
    )
    cfg = f"""\
global
    maxconn 1000

defaults
    mode tcp
    timeout connect 5s
    timeout client  30m
    timeout server  30m

listen stats
    bind *:{HAPROXY_STATS_PORT}
    mode http
    stats enable
    stats uri /

listen postgres_primary
    bind *:{HAPROXY_PRIMARY_PORT}
    option httpchk GET /primary
    http-check expect status 200
{back}

listen postgres_replicas
    bind *:{HAPROXY_REPLICA_PORT}
    balance roundrobin
    option httpchk GET /replica
    http-check expect status 200
{back}
"""
    safe = cfg.replace("'", "'\"'\"'")
    cmd = (
        f"sudo -n bash -c \"echo '{safe}' > /etc/haproxy/haproxy.cfg && "
        f"systemctl enable haproxy && "
        f"systemctl restart haproxy\""
    )
    return await _ssh_async(node, cmd, timeout=30)


def clone_db(node: dict, source_db: str, target_db: str) -> dict:
    return asyncio.run(clone_db_async(node, source_db, target_db))


async def clone_db_async(node: dict, source_db: str, target_db: str) -> dict:
    cmd = (
        f"sudo -n -u postgres pg_dump -d {shlex.quote(source_db)} -Fc -f /tmp/{source_db}.dump && "
        f"sudo -n -u postgres createdb {shlex.quote(target_db)} || sudo -n -u postgres psql -c 'CREATE DATABASE {shlex.quote(target_db)}' && "
        f"sudo -n -u postgres pg_restore -d {shlex.quote(target_db)} /tmp/{source_db}.dump && "
        f"echo CLONE_OK"
    )
    return await _ssh_async(node, cmd, timeout=600)


def upgrade_pg(node: dict, target_version: str = "17") -> dict:
    return asyncio.run(upgrade_pg_async(node, target_version))


async def upgrade_pg_async(node: dict, target_version: str = "17") -> dict:
    cmd = (
        f"set -e; "
        f"NEW=/usr/pgsql-{target_version}/bin; "
        f"OLD_BIN=$(ls -d /usr/pgsql-*/bin 2>/dev/null | grep -v {target_version} | head -1); "
        f"OLD_DATA=$(ls -d /var/lib/pgsql/*/data 2>/dev/null | grep -v {target_version} | head -1); "
        f"NEW_DATA=/var/lib/pgsql/{target_version}/data; "
        f"sudo -n systemctl stop postgresql || true; "
        f"sudo -n -u postgres $NEW/initdb -D $NEW_DATA || true; "
        f"sudo -n -u postgres $NEW/pg_upgrade "
        f"  --old-bindir=$OLD_BIN --old-datadir=$OLD_DATA "
        f"  --new-bindir=$NEW      --new-datadir=$NEW_DATA; "
        f"echo UPGRADE_OK"
    )
    return await _ssh_async(node, cmd, timeout=1800)


def reboot_node(node: dict) -> dict:
    return asyncio.run(reboot_node_async(node))


async def reboot_node_async(node: dict) -> dict:
    return await _ssh_async(node, "sudo reboot", timeout=10)


def service_action(node: dict, service: str, action: str) -> dict:
    return asyncio.run(service_action_async(node, service, action))


async def service_action_async(node: dict, service: str, action: str) -> dict:
    safe_svc = re.sub(r"[^A-Za-z0-9_.@-]", "", service)
    safe_act = action if action in ("start", "stop", "restart", "reload", "status", "enable", "disable") else "status"
    return await _ssh_async(node, f"sudo -n systemctl {safe_act} {safe_svc}", timeout=30)


async def run_psql_async(node: dict, sql: str, dbname: str = PG_DB) -> dict:
    """Run a SQL statement on a node via psql over SSH (no psycopg needed)."""
    safe = sql.replace("'", "'\"'\"'")
    return await _ssh_async(
        node,
        f"sudo -n -u postgres psql -d {shlex.quote(dbname)} -c \"{safe}\"",
        timeout=60,
    )


# ----------------------------------------------------------------------
# Cluster inventory helpers
# ----------------------------------------------------------------------

def primary_node() -> Optional[dict]:
    """Discover the current Patroni primary across all nodes."""
    import asyncio, urllib.request, json as _json
    nodes = hosts_mod.list_hosts()

    async def check(n):
        return await ssh_run(n["host"],
                             f"curl -s http://{n['host']}:{PATRONI_PORT}/health || echo DOWN",
                             n["user"], n["port"], n["key"], timeout=3)
    loop = asyncio.new_event_loop()
    try:
        results = loop.run_until_complete(asyncio.gather(*(check(n) for n in nodes)))
    finally:
        loop.close()
    for n, r in zip(nodes, results):
        out = r["stdout"].strip()
        if out == "UP" or "patroni" in out.lower():
            # ask /cluster
            try:
                with urllib.request.urlopen(f"http://{n['host']}:{PATRONI_PORT}/cluster", timeout=2) as resp:
                    cluster = _json.loads(resp.read().decode())
                for m in cluster.get("members", []):
                    if m.get("role") == "master" or m.get("state") == "running" and m.get("role") == "leader":
                        return hosts_mod.find_host(m.get("name", ""))
            except Exception:
                pass
    return None
