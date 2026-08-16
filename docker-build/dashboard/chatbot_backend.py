"""Chatbot backend for the dashboard.

Plugs into the local Ollama daemon (http://localhost:11434) using the
`llama3` model and exposes the dashboard's existing data sources as
**tools** the LLM can call.  The tool catalog is intentionally small
and deterministic — each tool returns a compact JSON blob that fits
inside the model's context window so the model can reason about the
state of the cluster without doing raw SSH itself.

Public surface:
    POST /api/chat   — single-turn chat (no history persistence)
                       body: { "message": "...", "model": "llama3" }
    GET  /api/chat/models — list locally available ollama models
    GET  /api/chat/tools  — list the tool catalog (debug)

Design notes:
    * No external dependencies beyond `httpx` (already a transitive
      dep of FastAPI in the project venv) and our own dashboard modules.
    * The agent loop is a single ReAct-style pass: ask ollama, if the
      response contains a tool call, dispatch it, append the result to
      the messages, and ask again.  We cap at 5 iterations.
    * We use Ollama's native `tool_calls` field when present, and fall
      back to scraping the first JSON object from the assistant content
      for models that don't emit it cleanly.
"""
from __future__ import annotations

import asyncio
import json
import os
import re
import shlex
import time
import traceback
from typing import Any, Optional

import httpx

from dashboard import hosts as hosts_mod
from dashboard import pg_ai, pg_client, redis_client, haproxy_client
from dashboard.ssh_client import ssh_run


OLLAMA_BASE_URL = os.getenv("OLLAMA_BASE_URL", "http://localhost:11434")
DEFAULT_MODEL   = os.getenv("OLLAMA_MODEL", "qwen2.5-coder:14b")
MAX_STEPS       = int(os.getenv("CHATBOT_MAX_STEPS", "5"))
REQUEST_TIMEOUT = float(os.getenv("CHATBOT_TIMEOUT", "60"))


# Models that support native tool-calling in Ollama.  llama3:latest and
# deepseek-coder-v2:16b do not (as of 2024-Q4 ollama builds) and will
# return a 400 if we hand them a `tools` array.  gemma4:31b is
# tool-capable in ollama >= 0.5.
TOOL_CAPABLE_MODELS = {"gemma4:31b", "gemma3:27b", "gemma3:12b",
                       "qwen2.5-coder:14b", "qwen2.5-coder:7b", "qwen2.5:14b",
                       "qwen2.5:7b", "qwen3.6:latest", "qwen3.6",
                       "llama3.1", "llama3.1:8b", "llama3.1:70b",
                       "mistral", "mistral-nemo", "command-r", "firefunction-v2",
                       "minimax-m3:cloud", "minimax-m3"}


# ---------------------------------------------------------------------------
# Tool catalog — what the LLM is allowed to ask us to do
# ---------------------------------------------------------------------------

TOOL_CATALOG: list[dict] = [
    {
        "type": "function",
        "function": {
            "name": "list_pg_nodes",
            "description": "List all pgnode cluster nodes with their IP addresses, role, and online status.",
            "parameters": {"type": "object", "properties": {}, "required": []},
        },
    },
    {
        "type": "function",
        "function": {
            "name": "patroni_status",
            "description": "Return the current Patroni cluster state: leader, replicas, timeline, lag, and per-node state. Auto-detects the current leader.",
            "parameters": {"type": "object", "properties": {}, "required": []},
        },
    },
    {
        "type": "function",
        "function": {
            "name": "patroni_failover",
            "description": "Trigger a manual Patroni failover. Use this ONLY when the user explicitly asks for it. Args: target (node to promote, e.g. 'pgnode2'), ssh_node (node to run the command on, e.g. 'pgnode1').",
            "parameters": {
                "type": "object",
                "properties": {
                    "target":  {"type": "string", "description": "Node to promote, e.g. 'pgnode2'."},
                    "ssh_node": {"type": "string", "description": "Node to run patronictl on, e.g. 'pgnode1'."},
                },
                "required": ["target"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "haproxy_overview",
            "description": "Return the HAProxy + Keepalived cluster entry point state: VIP owner, port reachability, and Patroni leader.",
            "parameters": {"type": "object", "properties": {}, "required": []},
        },
    },
    {
        "type": "function",
        "function": {
            "name": "run_pg_query",
            "description": "Run a read-only PostgreSQL query on the current Patroni leader. Returns rows as JSON. Args: sql (the SELECT query), dbname (default 'postgres').",
            "parameters": {
                "type": "object",
                "properties": {
                    "sql":    {"type": "string", "description": "Read-only SELECT to run."},
                    "dbname": {"type": "string", "default": "postgres"},
                },
                "required": ["sql"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "pg_table_sizes",
            "description": "Show the top N tables by total size on the current leader. Args: limit (default 10).",
            "parameters": {
                "type": "object",
                "properties": {"limit": {"type": "integer", "default": 10}},
                "required": [],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "pg_long_running_queries",
            "description": "Show queries that have been running for more than threshold_s seconds on the leader. Args: threshold_s (default 60).",
            "parameters": {
                "type": "object",
                "properties": {"threshold_s": {"type": "integer", "default": 60}},
                "required": [],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "pg_blocking_sessions",
            "description": "Show any currently blocking/blocked session pairs on the leader.",
            "parameters": {"type": "object", "properties": {}, "required": []},
        },
    },
    {
        "type": "function",
        "function": {
            "name": "ai_recommendations",
            "description": "Run the AI performance rule engine and return its current recommendations (replication lag, blocking, long queries, unused indexes, stale vacuum, etc.).",
            "parameters": {"type": "object", "properties": {}, "required": []},
        },
    },
    {
        "type": "function",
        "function": {
            "name": "list_redis_nodes",
            "description": "List all Redis cluster nodes with their role, IP, port, and status.",
            "parameters": {"type": "object", "properties": {}, "required": []},
        },
    },
    {
        "type": "function",
        "function": {
            "name": "redis_cluster_info",
            "description": "Return the Redis cluster state, slot distribution, and per-master shard health.",
            "parameters": {"type": "object", "properties": {}, "required": []},
        },
    },
    {
        "type": "function",
        "function": {
            "name": "redis_master_replica",
            "description": "Return per-node replication state: role, link status, offsets, lag, sync state.",
            "parameters": {"type": "object", "properties": {}, "required": []},
        },
    },
    {
        "type": "function",
        "function": {
            "name": "run_redis_cli",
            "description": "Run a single read-only Redis CLI command (e.g. INFO, SLOWLOG GET, DBSIZE) on the first reachable master. Args: cmd (the redis-cli command without 'redis-cli').",
            "parameters": {
                "type": "object",
                "properties": {"cmd": {"type": "string"}},
                "required": ["cmd"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "ssh_on_host",
            "description": "Run a single shell command on a pgnode or haproxy node over SSH and return its stdout. Use this for diagnostics only — never use it for actions that change state without asking. Args: host (e.g. 'pgnode1' or '192.168.32.130'), command (the shell command to run), timeout (default 20 seconds).",
            "parameters": {
                "type": "object",
                "properties": {
                    "host":    {"type": "string"},
                    "command": {"type": "string"},
                    "timeout": {"type": "integer", "default": 20},
                },
                "required": ["host", "command"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "top_processes",
            "description": "Show the top N processes (by CPU or memory) across the entire cluster in one call. Args: by ('cpu' or 'mem', default 'cpu'), n (default 10).",
            "parameters": {
                "type": "object",
                "properties": {
                    "by": {"type": "enum", "enum": ["cpu", "mem"], "default": "cpu"},
                    "n":  {"type": "integer", "default": 10},
                },
                "required": [],
            },
        },
    },
    # ---------- DBA: backup / restore ----------
    {
        "type": "function",
        "function": {
            "name": "pg_backup",
            "description": "Take a logical backup of a PostgreSQL database on the current Patroni leader with pg_dump. Returns the backup file path, size, and timestamp. Use this when the user asks to back up, dump, or snapshot a database. Args: dbname (database to dump, default 'postgres'), format ('c' custom / 'p' plain / 't' tar, default 'c'), out_dir (server-side directory, default /var/backups/pg).",
            "parameters": {
                "type": "object",
                "properties": {
                    "dbname": {"type": "string", "default": "postgres"},
                    "format": {"type": "enum", "enum": ["c", "p", "t"], "default": "c"},
                    "out_dir": {"type": "string", "default": "/var/backups/pg"},
                },
                "required": [],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "pg_backup_all",
            "description": "Take a cluster-wide backup of every database on the leader with pg_dumpall. Returns the file path. Args: out_dir (server-side directory, default /var/backups/pg).",
            "parameters": {
                "type": "object",
                "properties": {
                    "out_dir": {"type": "string", "default": "/var/backups/pg"},
                },
                "required": [],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "pg_list_backups",
            "description": "List existing backup files on the leader (default /var/backups/pg) with size and mtime. Args: out_dir (default /var/backups/pg).",
            "parameters": {
                "type": "object",
                "properties": {
                    "out_dir": {"type": "string", "default": "/var/backups/pg"},
                },
                "required": [],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "pg_restore",
            "description": "Restore a database from a custom/tar pg_dump file on the leader. Creates the target DB if it does not exist. Args: backup_file (absolute path on the leader), target_db (database to restore into, default same name as the source dump), new_db (if set, create and restore into this new database name).",
            "parameters": {
                "type": "object",
                "properties": {
                    "backup_file": {"type": "string"},
                    "target_db":   {"type": "string"},
                    "new_db":      {"type": "string"},
                },
                "required": ["backup_file"],
            },
        },
    },
    # ---------- DBA: DDL ----------
    {
        "type": "function",
        "function": {
            "name": "create_database",
            "description": "Create a new PostgreSQL database on the leader. Args: name (database name), owner (optional, default current user), encoding (default 'UTF8').",
            "parameters": {
                "type": "object",
                "properties": {
                    "name":     {"type": "string"},
                    "owner":    {"type": "string"},
                    "encoding": {"type": "string", "default": "UTF8"},
                },
                "required": ["name"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "create_schema",
            "description": "Create a new schema in a database on the leader. Args: dbname (default 'postgres'), schema (schema name), if_not_exists (bool, default true).",
            "parameters": {
                "type": "object",
                "properties": {
                    "dbname":        {"type": "string", "default": "postgres"},
                    "schema":        {"type": "string"},
                    "if_not_exists": {"type": "boolean", "default": True},
                },
                "required": ["schema"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "create_table",
            "description": "Create a new table. Args: dbname, schema (default 'public'), name (table name), columns (list of {name,type,nullable,default,primary_key} dicts), if_not_exists (bool, default true).",
            "parameters": {
                "type": "object",
                "properties": {
                    "dbname":        {"type": "string", "default": "postgres"},
                    "schema":        {"type": "string", "default": "public"},
                    "name":          {"type": "string"},
                    "columns": {
                        "type": "array",
                        "items": {
                            "type": "object",
                            "properties": {
                                "name":         {"type": "string"},
                                "type":         {"type": "string"},
                                "nullable":     {"type": "boolean", "default": True},
                                "default":      {"type": "string"},
                                "primary_key":  {"type": "boolean", "default": False},
                            },
                            "required": ["name", "type"],
                        },
                    },
                    "if_not_exists": {"type": "boolean", "default": True},
                },
                "required": ["name", "columns"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "create_index",
            "description": "Create an index on an existing table. Args: dbname, schema (default 'public'), table (table name), name (index name, optional — defaults to <table>_<cols>_idx), columns (list of column names), unique (bool, default false), method (default 'btree').",
            "parameters": {
                "type": "object",
                "properties": {
                    "dbname": {"type": "string", "default": "postgres"},
                    "schema": {"type": "string", "default": "public"},
                    "table":  {"type": "string"},
                    "name":   {"type": "string"},
                    "columns": {
                        "type": "array",
                        "items": {"type": "string"},
                    },
                    "unique": {"type": "boolean", "default": False},
                    "method":  {"type": "string",  "default": "btree"},
                },
                "required": ["table", "columns"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "insert_data",
            "description": "Insert one or more rows into a table. Args: dbname, schema (default 'public'), table (table name), rows (list of dicts, each mapping column→value). Maximum 500 rows per call.",
            "parameters": {
                "type": "object",
                "properties": {
                    "dbname": {"type": "string", "default": "postgres"},
                    "schema": {"type": "string", "default": "public"},
                    "table":  {"type": "string"},
                    "rows": {
                        "type": "array",
                        "items": {"type": "object"},
                    },
                },
                "required": ["table", "rows"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "vacuum_analyze",
            "description": "Run VACUUM (optionally ANALYZE) on a table to reclaim space and refresh statistics. Args: dbname, schema (default 'public'), table (table name; if omitted, runs on the whole DB), analyze (bool, default true), verbose (bool, default true).",
            "parameters": {
                "type": "object",
                "properties": {
                    "dbname":  {"type": "string", "default": "postgres"},
                    "schema":  {"type": "string", "default": "public"},
                    "table":   {"type": "string"},
                    "analyze": {"type": "boolean", "default": True},
                    "verbose": {"type": "boolean", "default": True},
                },
                "required": [],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "explain_query",
            "description": "Run EXPLAIN (FORMAT JSON) on a SELECT statement on the leader and return the plan tree. Args: sql (the SELECT to explain), dbname (default 'postgres'), analyze (bool — if true, runs EXPLAIN ANALYZE which actually executes the query).",
            "parameters": {
                "type": "object",
                "properties": {
                    "sql":     {"type": "string"},
                    "dbname":  {"type": "string", "default": "postgres"},
                    "analyze": {"type": "boolean", "default": False},
                },
                "required": ["sql"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "generate_perf_report",
            "description": "Generate a complete performance report (cluster topology, top tables, stale tables, unused indexes, long queries, blocking, replicas, recommendations) and save it as a self-contained HTML page. Returns a clickable URL the user can open. Args: dbname (default 'postgres').",
            "parameters": {
                "type": "object",
                "properties": {
                    "dbname": {"type": "string", "default": "postgres"},
                },
                "required": [],
            },
        },
    },
]


# ---------------------------------------------------------------------------
# Tool dispatch — what each tool actually does
# ---------------------------------------------------------------------------

def _truncate(s: str, n: int = 6000) -> str:
    if s is None:
        return ""
    s = str(s)
    return s if len(s) <= n else s[:n] + f"\n…(truncated, {len(s)-n} more chars)"


async def _tool_list_pg_nodes(_args: dict) -> str:
    nodes = []
    for n in hosts_mod.list_hosts():
        nodes.append({"name": n.get("name"), "host": n.get("host"),
                      "user": n.get("user"), "tags": n.get("tags", [])})
    return json.dumps({"nodes": nodes, "count": len(nodes)}, indent=2)


async def _tool_patroni_status(_args: dict) -> str:
    leader = pg_ai._leader_node()
    rep = await pg_ai.replica_status_async(leader, "postgres")
    # also pull /cluster REST
    import urllib.request
    cluster = None
    try:
        with urllib.request.urlopen(f"http://{leader['host']}:8008/cluster", timeout=2) as r:
            cluster = json.loads(r.read().decode())
    except Exception as e:
        cluster = {"error": f"{type(e).__name__}: {e}"}
    out = {
        "leader_node":   leader.get("name") or leader.get("host"),
        "leader_host":   leader.get("host"),
        "in_recovery":   rep.get("in_recovery"),
        "replicas":      rep.get("replicas", []),
        "patroni_cluster": cluster,
    }
    return json.dumps(out, indent=2, default=str)


async def _tool_patroni_failover(args: dict) -> str:
    target  = args.get("target")  or "pgnode2"
    ssh_node = args.get("ssh_node") or "pgnode1"
    result  = await haproxy_client.failover_async(target=target, ssh_node=ssh_node)
    return json.dumps(result, indent=2, default=str)


async def _tool_haproxy_overview(_args: dict) -> str:
    return json.dumps(await haproxy_client.cluster_overview_async(),
                      indent=2, default=str)


async def _tool_run_pg_query(args: dict) -> str:
    sql = (args.get("sql") or "").strip()
    dbname = args.get("dbname") or "postgres"
    if not sql:
        return json.dumps({"error": "sql is required"})
    # Safety: reject obvious writes unless the assistant includes the literal
    # marker `ALLOW_WRITE` (so a misbehaving model can't DROP tables).
    lowered = sql.lower().lstrip()
    if not lowered.startswith(("select", "with", "show", "explain", "values",
                               "table ", "--")) and "ALLOW_WRITE" not in sql:
        return json.dumps({
            "error": "read-only tool. Prefix destructive statements with -- ALLOW_WRITE"
        })
    leader = pg_ai._leader_node()
    try:
        r = await _psql_heredoc(sql, dbname=dbname, timeout=20)
        if r.get("exit_code", 0) != 0:
            return json.dumps({"error": r.get("stderr") or r.get("stdout") or "psql failed"})
        cols, rows = _parse_psql_table(r.get("stdout", ""))
        return json.dumps({"row_count": len(rows), "columns": cols,
                           "rows": rows[:200]}, indent=2, default=str)
    except Exception as e:
        return json.dumps({"error": f"{type(e).__name__}: {e}"})


async def _tool_pg_table_sizes(args: dict) -> str:
    limit = int(args.get("limit") or 10)
    leader = pg_ai._leader_node()
    res = await pg_ai.big_tables_async(leader, "postgres", limit=limit)
    return json.dumps(res, indent=2, default=str)


async def _tool_pg_long_running_queries(args: dict) -> str:
    threshold_s = int(args.get("threshold_s") or 60)
    leader = pg_ai._leader_node()
    res = await pg_ai.long_running_async(leader, "postgres", threshold_s=threshold_s)
    return json.dumps(res, indent=2, default=str)


async def _tool_pg_blocking_sessions(_args: dict) -> str:
    leader = pg_ai._leader_node()
    res = await pg_ai.blocking_async(leader, "postgres")
    return json.dumps(res, indent=2, default=str)


async def _tool_ai_recommendations(_args: dict) -> str:
    rep = await pg_ai.full_performance_report("postgres")
    return json.dumps({
        "leader": rep.get("leader"),
        "generated_at": rep.get("generated_at"),
        "recommendations": rep.get("recommendations", []),
    }, indent=2, default=str)


async def _tool_list_redis_nodes(_args: dict) -> str:
    info = redis_client.cluster_info() if hasattr(redis_client, "cluster_info") else {}
    nodes = redis_client.cluster_nodes() if hasattr(redis_client, "cluster_nodes") else []
    return json.dumps({
        "cluster_info": info,
        "nodes": nodes,
    }, indent=2, default=str)


async def _tool_redis_cluster_info(_args: dict) -> str:
    info = redis_client.cluster_info() if hasattr(redis_client, "cluster_info") else {}
    nodes = redis_client.cluster_nodes() if hasattr(redis_client, "cluster_nodes") else []
    return json.dumps({
        "info": info,
        "nodes": nodes,
        "masters_count": sum(1 for n in nodes if n.get("role") == "master"),
    }, indent=2, default=str)


async def _tool_redis_master_replica(_args: dict) -> str:
    if hasattr(redis_client, "master_replica_info"):
        return json.dumps(redis_client.master_replica_info(), indent=2, default=str)
    return json.dumps({"error": "master_replica_info not available"})


async def _tool_run_redis_cli(args: dict) -> str:
    cmd = (args.get("cmd") or "").strip()
    if not cmd:
        return json.dumps({"error": "cmd is required"})
    # Safety: reject writes
    blocked = {"flushall", "flushdb", "config", "shutdown", "replicaof",
               "cluster", "script", "eval", "bgrewriteaof", "bgsave", "save",
               "debug", "client", "replconf", "slaveof", "sync", "psync"}
    first = cmd.split()[0].lower() if cmd.split() else ""
    if first in blocked:
        return json.dumps({"error": f"command '{first}' is blocked for safety"})
    try:
        nodes = redis_client.cluster_nodes() if hasattr(redis_client, "cluster_nodes") else []
        masters = [n for n in nodes if n.get("role") == "master"]
        target = masters[0] if masters else (nodes[0] if nodes else None)
        if not target:
            return json.dumps({"error": "no redis nodes discovered"})
        host = target.get("host") or target.get("ip")
        port = int(target.get("port") or target.get("endpoint", "").split(":")[-1] or 6379)
        out = await asyncio.to_thread(redis_client.run_cli, host, port, cmd)
        return json.dumps({"host": host, "port": port, "result": out[:4000]}, indent=2)
    except Exception as e:
        return json.dumps({"error": f"{type(e).__name__}: {e}"})


async def _tool_ssh_on_host(args: dict) -> str:
    host_token = args.get("host")
    command    = args.get("command")
    timeout    = int(args.get("timeout") or 20)
    if not host_token or not command:
        return json.dumps({"error": "host and command are required"})
    h = hosts_mod.find_host(host_token)
    if not h:
        return json.dumps({"error": f"unknown host: {host_token}"})
    try:
        res = await ssh_run(h["host"], command, h.get("user", "vagrant"),
                            h.get("port", 22), h.get("key"), timeout=timeout)
        return json.dumps({
            "host": h.get("name"),
            "stdout": _truncate(res.get("stdout", "")),
            "stderr": _truncate(res.get("stderr", "")),
            "ok":     res.get("ok", True),
        }, indent=2)
    except Exception as e:
        return json.dumps({"error": f"{type(e).__name__}: {e}",
                           "trace": traceback.format_exc()[-2000:]})


async def _tool_top_processes(args: dict) -> str:
    by = (args.get("by") or "cpu").lower()
    n   = int(args.get("n") or 10)
    sort_key = "-%cpu" if by == "cpu" else "-%mem"
    cmd = f"ps -eo pid,user,comm,pcpu,pmem,etime --sort={sort_key} | head -n {n+1}"
    tasks = [ssh_on_host({"host": h["name"], "command": cmd, "timeout": 15})
             for h in hosts_mod.list_hosts()]
    results = await asyncio.gather(*tasks, return_exceptions=True)
    return json.dumps([r if isinstance(r, str) else json.dumps({"error": str(r)})
                       for r in results], indent=2)


# ---------------------------------------------------------------------------
# DBA: backup / restore
# ---------------------------------------------------------------------------

def _safe_ident(name: str, kind: str = "identifier") -> str:
    """Quote a SQL identifier safely. Reject anything that smells wrong."""
    if not name or not isinstance(name, str):
        raise ValueError(f"missing or invalid {kind}")
    if not re.match(r"^[A-Za-z_][A-Za-z0-9_]*$", name):
        raise ValueError(f"unsafe {kind}: {name!r} — only [A-Za-z0-9_] allowed")
    return '"' + name + '"'


async def _ssh_on_leader(cmd: str, timeout: int = 30) -> dict:
    leader = pg_ai._leader_node()
    res = await ssh_run(leader["host"], cmd, leader.get("user", "vagrant"),
                        leader.get("port", 22), leader.get("key"), timeout=timeout)
    return {"host": leader.get("name") or leader.get("host"),
            "stdout": res.get("stdout", ""),
            "stderr": res.get("stderr", ""),
            "ok":     res.get("ok", True),
            "exit_code": res.get("exit_code", 0)}


async def _psql_heredoc(sql: str, dbname: str = "postgres",
                        timeout: int = 60,
                        tuple_only: bool = False) -> dict:
    """Run a SQL statement on the leader by feeding psql via heredoc.

    Why heredoc and not pg_ai._psql_query?  The default _psql_query uses
    `sudo -n` and the bash escape-trick `"'"'"'` to embed single quotes
    inside double-quoted psql -c. On the vagrant boxes the sudo -n is fine
    for simple commands but the escape trick silently breaks for any
    query containing a literal `'`. Heredoc over stdin is rock solid: we
    never have to escape the SQL at the shell layer.

    Args:
      tuple_only: if True, use psql -tA (no headers, no aligned padding).
        Useful for queries whose result is a single JSON blob, like
        EXPLAIN (FORMAT JSON). Default False keeps the header line so
        `_parse_psql_table` can pick column names.
    """
    leader = pg_ai._leader_node()
    tag = "EOSQL_" + str(int(time.time() * 1000) % 10**8)
    flags = "-X -q -v ON_ERROR_STOP=1"
    if tuple_only:
        flags += " -tA"
    cmd = (f"sudo -u postgres psql {flags} "
           f"-d {shlex.quote(dbname)} <<'{tag}'\n{sql}\n{tag}")
    res = await ssh_run(leader["host"], cmd, leader.get("user", "vagrant"),
                        leader.get("port", 22), leader.get("key"),
                        timeout=timeout)
    return {"host": leader.get("name") or leader.get("host"),
            "stdout": res.get("stdout", ""),
            "stderr": res.get("stderr", ""),
            "exit_code": res.get("exit_code", 0)}


def _parse_psql_table(output: str) -> tuple[list[str], list[list[str]]]:
    """Parse psql's default aligned output into (columns, rows).

    Skips empty lines, separator lines like '----+----', and the trailing
    row-count footer '(N rows)'.
    """
    lines = [l.rstrip() for l in output.splitlines() if l.strip()]
    if not lines:
        return [], []
    # First line is the header
    columns = [c.strip() for c in lines[0].split("|")]
    rows = []
    for line in lines[1:]:
        # Skip lines that are purely alignment separators (contain no '|')
        if "|" not in line:
            continue
        if line.startswith("(") and "row" in line:
            continue
        cells = [c.strip() for c in line.split("|")]
        if len(cells) < len(columns):
            cells += [""] * (len(columns) - len(cells))
        rows.append(cells[:len(columns)])
    return columns, rows



async def _tool_pg_backup(args: dict) -> str:
    dbname = args.get("dbname") or "postgres"
    fmt    = (args.get("format") or "c").lower()
    out_dir = args.get("out_dir") or "/var/backups/pg"
    if fmt not in ("c", "p", "t"):
        return json.dumps({"error": "format must be c, p, or t"})
    safe_db = _safe_ident(dbname, "dbname")
    ts  = time.strftime("%Y%m%d-%H%M%S")
    ext = {"c": "dump", "p": "sql", "t": "tar"}[fmt]
    outfile = f"{out_dir}/{dbname}-{ts}.{ext}"
    try:
        _safe_ident(dbname, "dbname")
    except ValueError as e:
        return json.dumps({"error": str(e)})
    try:
        # Ensure out_dir exists, then run pg_dump
        cmd = (f"sudo -u postgres mkdir -p {out_dir} && "
               f"sudo -u postgres pg_dump -F {fmt} -d {safe_db} -f {outfile} && "
               f"ls -l {outfile}")
        res = await _ssh_on_leader(cmd, timeout=120)
        if not res["ok"] or res["exit_code"] != 0:
            return json.dumps({"error": "pg_dump failed",
                               "stderr": res["stderr"], "stdout": res["stdout"]},
                              indent=2)
        # Try to capture size
        size = ""
        for line in res["stdout"].splitlines():
            if outfile in line:
                size = line.strip()
        return json.dumps({
            "ok": True,
            "dbname": dbname,
            "format": fmt,
            "backup_file": outfile,
            "ls": size or res["stdout"].strip(),
            "host": res["host"],
        }, indent=2)
    except Exception as e:
        return json.dumps({"error": f"{type(e).__name__}: {e}",
                           "trace": traceback.format_exc()[-1500:]}, indent=2)


async def _tool_pg_backup_all(args: dict) -> str:
    out_dir = args.get("out_dir") or "/var/backups/pg"
    ts = time.strftime("%Y%m%d-%H%M%S")
    outfile = f"{out_dir}/cluster-all-{ts}.sql"
    try:
        cmd = (f"sudo -u postgres mkdir -p {out_dir} && "
               f"sudo -u postgres pg_dumpall -f {outfile} && "
               f"ls -l {outfile}")
        res = await _ssh_on_leader(cmd, timeout=180)
        if not res["ok"] or res["exit_code"] != 0:
            return json.dumps({"error": "pg_dumpall failed",
                               "stderr": res["stderr"]}, indent=2)
        return json.dumps({
            "ok": True,
            "backup_file": outfile,
            "ls": res["stdout"].strip(),
            "host": res["host"],
        }, indent=2)
    except Exception as e:
        return json.dumps({"error": f"{type(e).__name__}: {e}"}, indent=2)


async def _tool_pg_list_backups(args: dict) -> str:
    out_dir = args.get("out_dir") or "/var/backups/pg"
    # Use stat to get accurate byte sizes (ls -lh humanizes) and a
    # JSON-friendly one-line-per-file format.
    cmd = (f"cd {shlex.quote(out_dir)} 2>/dev/null && "
           "ls -1 *.dump *.sql *.tar 2>/dev/null | while read f; do "
           "  s=$(stat -c %s \"$f\"); "
           "  ts=$(stat -c %y \"$f\"); "
           "  echo \"$f|$s|$ts\"; "
           "done | sort -t'|' -k3 -r")
    res = await _ssh_on_leader(cmd, timeout=15)
    files = []
    for line in res.get("stdout", "").splitlines():
        line = line.strip()
        if not line or "|" not in line:
            continue
        parts = line.split("|", 2)
        if len(parts) == 3:
            name, size, mtime = parts
            try:
                size_b = int(size)
            except ValueError:
                size_b = 0
            files.append({
                "file":     name,
                "size":     size_b,
                "size_mb":  round(size_b / (1024 * 1024), 2),
                "modified": mtime,
            })
    return json.dumps({
        "out_dir": out_dir,
        "host":    res.get("host"),
        "count":   len(files),
        "files":   files[:50],
        "stderr":  res.get("stderr", ""),
    }, indent=2)


async def _tool_pg_restore(args: dict) -> str:
    backup_file = args.get("backup_file")
    target_db   = args.get("target_db")
    new_db      = args.get("new_db")
    if not backup_file:
        return json.dumps({"error": "backup_file is required"})
    # If a new_db is given, we create it first, then restore into it.
    target = new_db or target_db
    if not target:
        # Try to infer from the filename pattern <dbname>-<ts>.<ext>
        m = re.match(r"^/?.*/([^/]+)-\d{8}-\d{6}\.(dump|sql|tar)$", backup_file)
        if m:
            target = m.group(1)
        else:
            return json.dumps({"error": "target_db or new_db is required"})
    try:
        _safe_ident(target, "target database name")
    except ValueError as e:
        return json.dumps({"error": str(e)})

    steps = []
    if new_db:
        # Create the target database
        create = await _ssh_on_leader(
            f"sudo -u postgres psql -tAc \"SELECT 1 FROM pg_database WHERE datname='{new_db}'\"",
            timeout=15,
        )
        if "1" not in create["stdout"]:
            cr = await _ssh_on_leader(
                f'sudo -u postgres createdb "{new_db}"', timeout=30)
            steps.append({"step": "createdb", "stdout": cr["stdout"],
                          "stderr": cr["stderr"], "ok": cr["ok"]})
            if not cr["ok"]:
                return json.dumps({"error": "createdb failed", "steps": steps},
                                  indent=2)
        else:
            steps.append({"step": "createdb", "note": "database already exists"})

    # Determine restore flags from extension
    if backup_file.endswith(".dump"):
        restore_cmd = f'sudo -u postgres pg_restore -d "{target}" --no-owner --no-privileges {backup_file}'
    elif backup_file.endswith(".tar"):
        restore_cmd = f'sudo -u postgres pg_restore -d "{target}" --no-owner --no-privileges -F t {backup_file}'
    else:
        restore_cmd = f'sudo -u postgres psql -d "{target}" -f {backup_file}'

    res = await _ssh_on_leader(restore_cmd, timeout=300)
    steps.append({"step": "restore", "ok": res["ok"],
                  "exit_code": res.get("exit_code"),
                  "stdout_tail": res["stdout"][-1500:],
                  "stderr_tail": res["stderr"][-1500:]})
    return json.dumps({"ok": res["ok"], "target_db": target,
                       "backup_file": backup_file, "steps": steps}, indent=2,
                      default=str)


# ---------------------------------------------------------------------------
# DBA: DDL helpers
# ---------------------------------------------------------------------------

async def _tool_create_database(args: dict) -> str:
    name     = args.get("name")
    owner    = args.get("owner")
    encoding = args.get("encoding") or "UTF8"
    if not name:
        return json.dumps({"error": "name is required"})
    try:
        _safe_ident(name, "database name")
        if owner:
            _safe_ident(owner, "owner")
    except ValueError as e:
        return json.dumps({"error": str(e)})
    leader = pg_ai._leader_node()
    # Step 1: does the database already exist? Use the heredoc helper which
    # is reliable on hosts where the bash escape-trick returns empty rows.
    check_sql = f"SELECT 1 FROM pg_database WHERE datname = '{name.replace(chr(39), chr(39)+chr(39))}'"
    try:
        check = await _psql_heredoc(check_sql, dbname='postgres',
                                    timeout=15)
        if check.get("exit_code", 0) != 0:
            return json.dumps({"error": "existence check failed",
                               "stderr": check.get("stderr")}, indent=2)
        cols, rows = _parse_psql_table(check.get("stdout", ""))
        if rows and rows[0] and str(rows[0][0]).strip() == "1":
            return json.dumps({"ok": True, "database": name,
                               "note": "already exists",
                               "encoding": encoding, "owner": owner}, indent=2)
    except Exception as e:
        return json.dumps({"error": f"check failed: {e}"}, indent=2)
    # Step 2: createdb shell command. We can't use `psql -c "CREATE DATABASE …"`
    # because psql -c wraps the command in an implicit transaction and CREATE
    # DATABASE cannot run inside one. createdb uses libpq directly.
    try:
        bash_cmd = f"sudo -u postgres createdb -E {encoding} " + shlex.quote(name)
        res = await _ssh_on_leader(bash_cmd, timeout=30)
        if res.get("exit_code", 0) != 0:
            return json.dumps({"error": "createdb failed",
                               "stderr": res["stderr"],
                               "stdout": res["stdout"]}, indent=2)
    except Exception as e:
        return json.dumps({"error": f"{type(e).__name__}: {e}"}, indent=2)
    # Step 3: optional ownership
    if owner:
        own_sql = f'ALTER DATABASE "{name}" OWNER TO "{owner}"'
        try:
            own_res = await _ssh_on_leader(
                "sudo -u postgres psql -X -v ON_ERROR_STOP=1 -c " + json.dumps(own_sql),
                timeout=15)
            if own_res.get("exit_code", 0) != 0:
                return json.dumps({
                    "ok": True, "warning": "created but ALTER OWNER failed",
                    "stderr": own_res["stderr"], "database": name,
                }, indent=2)
        except Exception as e:
            return json.dumps({
                "ok": True, "warning": f"created but ALTER OWNER error: {e}",
                "database": name,
            }, indent=2)
    # Step 4: verify
    try:
        v = await _psql_heredoc(check_sql, dbname='postgres',
                                 timeout=15)
        ok = (v.get("exit_code", 0) == 0 and "1" in v.get("stdout", ""))
    except Exception:
        ok = False
    return json.dumps({
        "ok": ok, "database": name, "owner": owner, "encoding": encoding,
    }, indent=2)


async def _tool_create_schema(args: dict) -> str:
    dbname = args.get("dbname") or "postgres"
    schema = args.get("schema")
    ife    = "IF NOT EXISTS " if args.get("if_not_exists", True) else ""
    if not schema:
        return json.dumps({"error": "schema is required"})
    try:
        _safe_ident(schema, "schema name")
    except ValueError as e:
        return json.dumps({"error": str(e)})
    sql = f'CREATE SCHEMA {ife}"{schema}"'
    leader = pg_ai._leader_node()
    try:
        r = await _psql_heredoc(sql, dbname=dbname, timeout=15)
        if r.get("exit_code", 0) != 0:
            return json.dumps({"error": r.get("stderr") or "CREATE SCHEMA failed",
                               "sql": sql}, indent=2)
        return json.dumps({
            "ok": True, "dbname": dbname, "schema": schema,
            "command_tag": "CREATE SCHEMA", "stdout": r.get("stdout", "").strip(),
        }, indent=2, default=str)
    except Exception as e:
        return json.dumps({"error": f"{type(e).__name__}: {e}", "sql": sql},
                          indent=2)


async def _tool_create_table(args: dict) -> str:
    dbname = args.get("dbname") or "postgres"
    schema = args.get("schema") or "public"
    name   = args.get("name")
    cols   = args.get("columns") or []
    ife    = "IF NOT EXISTS " if args.get("if_not_exists", True) else ""
    if not name or not cols:
        return json.dumps({"error": "name and columns are required"})
    try:
        _safe_ident(name, "table name")
        _safe_ident(schema, "schema name")
        for c in cols:
            _safe_ident(c["name"], "column name")
            if not c.get("type"):
                raise ValueError(f"column {c['name']} missing type")
    except ValueError as e:
        return json.dumps({"error": str(e)})
    parts = []
    for c in cols:
        col = f'"{c["name"]}" {c["type"]}'
        if c.get("primary_key"):
            col += " PRIMARY KEY"
        elif not c.get("nullable", True):
            col += " NOT NULL"
        if c.get("default") is not None:
            col += f" DEFAULT {c['default']}"
        parts.append(col)
    sql = f'CREATE TABLE {ife}"{schema}"."{name}" ({", ".join(parts)})'
    leader = pg_ai._leader_node()
    try:
        r = await _psql_heredoc(sql, dbname=dbname, timeout=20)
        if r.get("exit_code", 0) != 0:
            return json.dumps({"error": r.get("stderr") or "CREATE TABLE failed",
                               "sql": sql}, indent=2)
        return json.dumps({
            "ok": True, "dbname": dbname, "schema": schema, "table": name,
            "sql": sql, "stdout": r.get("stdout", "").strip(),
        }, indent=2, default=str)
    except Exception as e:
        return json.dumps({"error": f"{type(e).__name__}: {e}", "sql": sql},
                          indent=2)


async def _tool_create_index(args: dict) -> str:
    dbname = args.get("dbname") or "postgres"
    schema = args.get("schema") or "public"
    table  = args.get("table")
    name   = args.get("name")
    cols   = args.get("columns") or []
    unique = "UNIQUE " if args.get("unique") else ""
    method = (args.get("method") or "btree").lower()
    if not table or not cols:
        return json.dumps({"error": "table and columns are required"})
    try:
        _safe_ident(table, "table name")
        _safe_ident(schema, "schema name")
        for c in cols:
            _safe_ident(c, "column name")
    except ValueError as e:
        return json.dumps({"error": str(e)})
    if method not in ("btree", "hash", "gin", "gist", "brin", "spgist"):
        return json.dumps({"error": f"unsupported method {method}"})
    if not name:
        name = f"{table}_" + "_".join(cols) + "_idx"
    try:
        _safe_ident(name, "index name")
    except ValueError as e:
        return json.dumps({"error": str(e)})
    quoted_cols = ", ".join(f'"{c}"' for c in cols)
    sql = (f'CREATE {unique}INDEX "{name}" ON "{schema}"."{table}" '
           f'USING {method} ({quoted_cols})')
    leader = pg_ai._leader_node()
    try:
        r = await _psql_heredoc(sql, dbname=dbname, timeout=20)
        if r.get("exit_code", 0) != 0:
            return json.dumps({"error": r.get("stderr") or "CREATE INDEX failed",
                               "sql": sql}, indent=2)
        return json.dumps({
            "ok": True, "dbname": dbname, "schema": schema, "table": table,
            "index": name, "columns": cols, "method": method,
            "unique": bool(unique), "sql": sql,
            "stdout": r.get("stdout", "").strip(),
        }, indent=2, default=str)
    except Exception as e:
        return json.dumps({"error": f"{type(e).__name__}: {e}", "sql": sql},
                          indent=2)


async def _tool_insert_data(args: dict) -> str:
    dbname = args.get("dbname") or "postgres"
    schema = args.get("schema") or "public"
    table  = args.get("table")
    rows   = args.get("rows") or []
    if not table or not rows:
        return json.dumps({"error": "table and rows are required"})
    if len(rows) > 500:
        return json.dumps({"error": "max 500 rows per call"})
    try:
        _safe_ident(table, "table name")
        _safe_ident(schema, "schema name")
    except ValueError as e:
        return json.dumps({"error": str(e)})
    leader = pg_ai._leader_node()
    inserted = 0
    for row in rows:
        if not isinstance(row, dict) or not row:
            return json.dumps({"error": "each row must be a non-empty object"})
        for c in row.keys():
            try:
                _safe_ident(c, "column name")
            except ValueError as e:
                return json.dumps({"error": str(e)})
        cols = ", ".join(f'"{c}"' for c in row.keys())
        # Values: text-quote everything; let PostgreSQL cast.
        vals = []
        for v in row.values():
            if v is None:
                vals.append("NULL")
            elif isinstance(v, (int, float)):
                vals.append(str(v))
            elif isinstance(v, bool):
                vals.append("TRUE" if v else "FALSE")
            else:
                s = str(v).replace("'", "''")
                vals.append(f"'{s}'")
        sql = (f'INSERT INTO "{schema}"."{table}" ({cols}) VALUES '
               f'({", ".join(vals)})')
        try:
            r = await _psql_heredoc(sql, dbname=dbname, timeout=10)
            if r.get("exit_code", 0) != 0:
                return json.dumps({
                    "error": f"insert failed at row {inserted + 1}: "
                             f"{r.get('stderr') or r.get('stdout') or 'unknown'}",
                    "row": row, "sql": sql,
                }, indent=2)
            inserted += 1
        except Exception as e:
            return json.dumps({
                "error": f"insert failed at row {inserted + 1}: {e}",
                "row": row, "sql": sql,
            }, indent=2)
    return json.dumps({
        "ok": True, "dbname": dbname, "schema": schema, "table": table,
        "inserted": inserted, "requested": len(rows),
    }, indent=2)


# ---------------------------------------------------------------------------
# DBA: maintenance & analysis
# ---------------------------------------------------------------------------

async def _tool_vacuum_analyze(args: dict) -> str:
    dbname  = args.get("dbname") or "postgres"
    schema  = args.get("schema") or "public"
    table   = args.get("table")
    analyze = "ANALYZE" if args.get("analyze", True) else ""
    verbose = "VERBOSE" if args.get("verbose", True) else ""
    target  = f'"{schema}"."{table}"' if table else dbname
    if table:
        try:
            _safe_ident(table, "table name")
            _safe_ident(schema, "schema name")
        except ValueError as e:
            return json.dumps({"error": str(e)})
    leader = pg_ai._leader_node()
    sql = f"VACUUM {verbose} {analyze} {target}".strip().replace("  ", " ")
    try:
        # VACUUM may not return rows; just check exit code
        r = await _psql_heredoc(sql, dbname=dbname, timeout=120)
        if r.get("exit_code", 0) != 0:
            return json.dumps({"error": r.get("stderr") or "VACUUM failed",
                               "sql": sql}, indent=2)
        return json.dumps({
            "ok": True, "dbname": dbname, "target": target,
            "command_tag": "VACUUM" + (" ANALYZE" if analyze else ""),
            "stdout": r.get("stdout", "").strip(),
        }, indent=2, default=str)
    except Exception as e:
        return json.dumps({"error": f"{type(e).__name__}: {e}", "sql": sql},
                          indent=2)


async def _tool_explain_query(args: dict) -> str:
    sql     = (args.get("sql") or "").strip()
    dbname  = args.get("dbname") or "postgres"
    analyze = bool(args.get("analyze"))
    if not sql:
        return json.dumps({"error": "sql is required"})
    if not analyze and not sql.lower().lstrip().startswith(("select", "with",
                                                            "values", "table ")):
        return json.dumps({"error": "EXPLAIN only allowed on SELECT-like statements unless analyze=true"})
    leader = pg_ai._leader_node()
    explain_sql = f"EXPLAIN (FORMAT JSON, ANALYZE {str(analyze).upper()}, BUFFERS TRUE) {sql}"
    try:
        # Use -tA so the JSON comes back on one line — we can json.loads it
        # directly without dealing with psql's wrap padding / "+" markers.
        r = await _psql_heredoc(explain_sql, dbname=dbname,
                                timeout=60, tuple_only=True)
        if r.get("exit_code", 0) != 0:
            return json.dumps({"error": r.get("stderr") or "EXPLAIN failed",
                               "sql": explain_sql}, indent=2)
        plan_text = r.get("stdout", "").strip()
        if not plan_text:
            return json.dumps({"error": "EXPLAIN returned no plan"}, indent=2)
        try:
            plan = json.loads(plan_text)
        except (TypeError, json.JSONDecodeError):
            plan = plan_text
        # Compute a quick summary
        summary = {"analyze": analyze, "dbname": dbname}
        try:
            root = plan[0]["Plan"] if isinstance(plan, list) and plan else None
            if root:
                summary["node_type"]      = root.get("Node Type")
                summary["total_time_ms"]  = round(root.get("Actual Total Time") or
                                                  root.get("Total Time") or 0, 2)
                summary["rows_planned"]   = root.get("Plan Rows")
                summary["rows_actual"]    = root.get("Actual Rows")
                summary["shared_buffers"] = (root.get("Actual Shared Read Blocks") or 0) + \
                                            (root.get("Actual Shared Written Blocks") or 0)
        except Exception:
            pass
        return json.dumps({"ok": True, "summary": summary, "plan": plan},
                          indent=2, default=str)
    except Exception as e:
        return json.dumps({"error": f"{type(e).__name__}: {e}"}, indent=2)


# ---------------------------------------------------------------------------
# DBA: HTML performance report
# ---------------------------------------------------------------------------

async def _tool_generate_perf_report(args: dict) -> str:
    """Chatbot-tool wrapper.  Delegates to the public `build_perf_report`."""
    try:
        meta = await build_perf_report(
            dbname=args.get("dbname") or "postgres",
            target=args.get("target"),
        )
    except Exception as e:
        return json.dumps({"error": f"failed to gather report data: {e}"},
                          indent=2)
    return json.dumps(meta, indent=2)
    blocking    = report.get("blocking", [])
    replicas    = report.get("replicas", [])
    in_recovery = report.get("in_recovery", False)
    recs        = report.get("recommendations", [])

    sev_emoji = {"critical": "🔴", "warning": "🟡", "info": "🔵"}

    def esc(s):
        return ("" if s is None else str(s)).replace("&", "&amp;") \
            .replace("<", "&lt;").replace(">", "&gt;").replace('"', "&quot;")

    def table_html(rows, headers):
        if not rows:
            return "<p><em>No data.</em></p>"
        out = ["<table><thead><tr>"]
        for h in headers:
            out.append(f"<th>{esc(h)}</th>")
        out.append("</tr></thead><tbody>")
        for r in rows:
            out.append("<tr>")
            for h in headers:
                v = r.get(h, "—") if isinstance(r, dict) else "—"
                out.append(f"<td>{esc(v)}</td>")
            out.append("</tr>")
        out.append("</tbody></table>")
        return "".join(out)

    # Build a clickable suggestions list
    rec_html = ""
    if recs:
        rec_html = "<ul class='recs'>"
        for r in recs:
            sev = (r.get("severity") or "info").lower()
            emoji = sev_emoji.get(sev, "•")
            fix_block = ""
            if r.get("fix"):
                fix_block = (
                    "<div class='rec-fix'><b>Fix:</b> "
                    + esc(r.get("fix", "")) + "</div>"
                )
            rec_html += (
                f"<li><b>{emoji} [{esc(sev.upper())}] {esc(r.get('title',''))}</b>"
                f"<div class='rec-detail'>{esc(r.get('detail',''))}</div>"
                f"{fix_block}"
                f"</li>"
            )
        rec_html += "</ul>"
    else:
        rec_html = "<p class='ok'>✅ No issues detected.</p>"

    html = f"""<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8" />
<title>PostgreSQL Performance Report — {esc(leader)}</title>
<style>
  body {{ font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", Roboto,
                     sans-serif; background: #0f172a; color: #e2e8f0;
          margin: 0; padding: 24px; }}
  h1   {{ color: #5eead4; margin: 0 0 4px 0; }}
  h2   {{ color: #93c5fd; border-bottom: 1px solid #334155; padding-bottom: 4px;
          margin-top: 32px; }}
  .meta {{ color: #94a3b8; font-size: 13px; margin-bottom: 16px; }}
  .card {{ background: #1e293b; border: 1px solid #334155; border-radius: 10px;
          padding: 16px; margin: 12px 0; }}
  table {{ width: 100%; border-collapse: collapse; font-size: 13px; }}
  th, td {{ text-align: left; padding: 6px 8px; border-bottom: 1px solid #334155; }}
  th     {{ background: #0b1220; color: #5eead4; position: sticky; top: 0; }}
  tr:hover td {{ background: #243046; }}
  .grid {{ display: grid; grid-template-columns: repeat(2, 1fr); gap: 12px; }}
  .kpi  {{ background: #1e293b; border: 1px solid #334155; border-radius: 10px;
          padding: 14px; }}
  .kpi .v  {{ font-size: 28px; font-weight: 700; color: #5eead4; }}
  .kpi .l  {{ font-size: 12px; color: #94a3b8; text-transform: uppercase;
              letter-spacing: 0.04em; }}
  .recs li {{ margin: 8px 0; padding: 10px 12px; background: #0b1220;
              border-left: 3px solid #5eead4; border-radius: 4px; }}
  .rec-detail {{ font-size: 13px; color: #cbd5e1; margin-top: 4px; }}
  .rec-fix    {{ font-size: 12.5px; color: #94a3b8; margin-top: 4px;
                  font-family: ui-monospace, Menlo, monospace; }}
  .ok  {{ color: #4ade80; }}
  .bad {{ color: #f87171; }}
  .pill {{ display: inline-block; background: #334155; color: #cbd5e1;
          padding: 2px 8px; border-radius: 999px; font-size: 11px;
          margin-right: 4px; }}
  code {{ background: #0b1220; padding: 1px 5px; border-radius: 3px;
          font-family: ui-monospace, Menlo, monospace; font-size: 12.5px; }}
</style>
</head>
<body>
<h1>🐘 PostgreSQL Performance Report</h1>
<div class="meta">
  Leader / host: <b>{esc(leader)}</b>
  &nbsp;·&nbsp; DB: <b>{esc(dbname)}</b>
  &nbsp;·&nbsp; Generated: <b>{esc(generated)}</b>
  &nbsp;·&nbsp; Mode: <span class="pill">{('REPLICA' if in_recovery else 'PRIMARY')}</span>
</div>

<div class="grid">
  <div class="kpi"><div class="v">{len(tables)}</div>
    <div class="l">tables scanned</div></div>
  <div class="kpi"><div class="v">{len(stale)}</div>
    <div class="l">stale tables</div></div>
  <div class="kpi"><div class="v">{len(indexes)}</div>
    <div class="l">indexes tracked</div></div>
  <div class="kpi"><div class="v">{len(long_q)}</div>
    <div class="l">long queries (&gt; 5m)</div></div>
  <div class="kpi"><div class="v">{len(blocking)}</div>
    <div class="l">blocking pairs</div></div>
  <div class="kpi"><div class="v">{len(replicas)}</div>
    <div class="l">replicas</div></div>
</div>

<h2>🎯 AI Recommendations</h2>
<div class="card">{rec_html}</div>

<h2>📦 Top tables by size</h2>
<div class="card">{table_html(tables[:20], ['schemaname','table_name','total_pretty','n_live_tup','n_dead_tup','seq_scan','idx_scan'])}</div>

<h2>🧹 Tables not vacuumed / analyzed recently</h2>
<div class="card">{table_html(stale[:20], ['schemaname','relname','last_vacuum','last_autovacuum','last_analyze','last_autoanalyze'])}</div>

<h2>📇 Index usage (lowest scans first)</h2>
<div class="card">{table_html(indexes[:25], ['schemaname','table_name','index_name','idx_scan','idx_tup_read','idx_tup_fetch'])}</div>

<h2>⏱ Long-running queries</h2>
<div class="card">{table_html(long_q[:20], ['pid','usename','datname','state','duration','query'])}</div>

<h2>🔒 Blocking sessions</h2>
<div class="card">{table_html(blocking[:20], ['blocked_pid','blocked_duration','blocking_pid','blocking_duration','blocked_query'])}</div>

<h2>🌐 Replica status</h2>
<div class="card">{table_html(replicas, ['client_addr','state','sync_state','sent_lsn','replay_lsn','replay_lag'])}</div>

<hr style="border-color:#334155;margin-top:32px" />
<div class="meta">Generated by the AI-Monitor chatbot · {esc(generated)}</div>
</body>
</html>"""

    # Write the report
    fname = f"perf-{leader or 'cluster'}-{time.strftime('%Y%m%d-%H%M%S')}.html"
    # Sanitize filename
    fname = re.sub(r"[^A-Za-z0-9._-]", "_", fname)
    static_reports_dir = os.path.join(os.path.dirname(__file__), "static",
                                     "reports")
    os.makedirs(static_reports_dir, exist_ok=True)
    out_path = os.path.join(static_reports_dir, fname)
    with open(out_path, "w", encoding="utf-8") as f:
        f.write(html)
    return json.dumps({
        "ok": True,
        "file": fname,
        "url":  f"/static/reports/{fname}",
        "path": out_path,
        "leader": leader,
        "kpis": {
            "tables": len(tables),
            "stale_tables": len(stale),
            "indexes": len(indexes),
            "long_queries": len(long_q),
            "blocking": len(blocking),
            "replicas": len(replicas),
            "recommendations": len(recs),
        },
        "generated_at": generated,
    }, indent=2)


# ---------------------------------------------------------------------------
# Public re-usable builder (used by /api/pg/ai/report and the chatbot tool)
# ---------------------------------------------------------------------------

def _esc(s):
    return ("" if s is None else str(s)).replace("&", "&amp;") \
        .replace("<", "&lt;").replace(">", "&gt;").replace('"', "&quot;")


def _table_html(rows, headers):
    if not rows:
        return "<p><em>No data.</em></p>"
    out = ["<table><thead><tr>"]
    for h in headers:
        out.append(f"<th>{_esc(h)}</th>")
    out.append("</tr></thead><tbody>")
    for r in rows:
        out.append("<tr>")
        for h in headers:
            v = r.get(h)
            out.append(f"<td>{_esc(v if v is not None else '—')}</td>")
        out.append("</tr>")
    out.append("</tbody></table>")
    return "".join(out)


def _rec_html(recs):
    if not recs:
        return "<p class='ok'>✅ No issues detected.</p>"
    sev_emoji = {"critical": "🔴", "warning": "🟡", "info": "🔵"}
    items = []
    for r in recs:
        sev = (r.get("severity") or "info").lower()
        emoji = sev_emoji.get(sev, "🔵")
        items.append(
            f"<li><strong>{emoji} {_esc(r.get('title',''))}</strong>"
            f"<div class='rec-detail'>{_esc(r.get('detail',''))}</div>"
            f"<div class='rec-fix'>{_esc(r.get('fix',''))}</div></li>")
    return "<ul class='recs'>" + "".join(items) + "</ul>"


def render_perf_html(report: dict) -> str:
    """Build the standalone HTML report from a `pg_ai.full_performance_report`
    payload.  Pure function — no I/O."""
    leader      = report.get("leader", "unknown")
    dbname      = report.get("dbname", "postgres")
    schema      = report.get("schema", "public")
    generated   = report.get("generated_at",
                             time.strftime("%Y-%m-%d %H:%M:%S"))
    tables      = report.get("tables", [])
    stale       = report.get("stale", [])
    indexes     = report.get("indexes", [])
    long_q      = report.get("long", [])
    blocking    = report.get("blocking", [])
    replicas    = report.get("replicas", [])
    in_recovery = report.get("in_recovery", False)
    recs        = report.get("recommendations", [])
    mode        = "REPLICA" if in_recovery else "PRIMARY"
    return f"""<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8" />
<title>PostgreSQL Performance Report — {_esc(leader)}</title>
<style>
  body {{ font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", Roboto,
                     sans-serif; background: #0f172a; color: #e2e8f0;
          margin: 0; padding: 24px; }}
  h1   {{ color: #5eead4; margin: 0 0 4px 0; }}
  h2   {{ color: #93c5fd; border-bottom: 1px solid #334155; padding-bottom: 4px;
          margin-top: 32px; }}
  .meta {{ color: #94a3b8; font-size: 13px; margin-bottom: 16px; }}
  .card {{ background: #1e293b; border: 1px solid #334155; border-radius: 10px;
          padding: 16px; margin: 12px 0; }}
  table {{ width: 100%; border-collapse: collapse; font-size: 13px; }}
  th, td {{ text-align: left; padding: 6px 8px; border-bottom: 1px solid #334155; }}
  th     {{ background: #0b1220; color: #5eead4; position: sticky; top: 0; }}
  tr:hover td {{ background: #243046; }}
  .grid {{ display: grid; grid-template-columns: repeat(2, 1fr); gap: 12px; }}
  .kpi  {{ background: #1e293b; border: 1px solid #334155; border-radius: 10px;
          padding: 14px; }}
  .kpi .v  {{ font-size: 28px; font-weight: 700; color: #5eead4; }}
  .kpi .l  {{ font-size: 12px; color: #94a3b8; text-transform: uppercase;
              letter-spacing: 0.04em; }}
  .recs li {{ margin: 8px 0; padding: 10px 12px; background: #0b1220;
              border-left: 3px solid #5eead4; border-radius: 4px; }}
  .rec-detail {{ font-size: 13px; color: #cbd5e1; margin-top: 4px; }}
  .rec-fix    {{ font-size: 12.5px; color: #94a3b8; margin-top: 4px;
                  font-family: ui-monospace, Menlo, monospace; }}
  .ok  {{ color: #4ade80; }}
  .bad {{ color: #f87171; }}
  .pill {{ display: inline-block; background: #334155; color: #cbd5e1;
          padding: 2px 8px; border-radius: 999px; font-size: 11px;
          margin-right: 4px; }}
  code {{ background: #0b1220; padding: 1px 5px; border-radius: 3px;
          font-family: ui-monospace, Menlo, monospace; font-size: 12.5px; }}
</style>
</head>
<body>
<h1>🐘 PostgreSQL Performance Report</h1>
<div class="meta">
  Leader / host: <b>{_esc(leader)}</b>
  &nbsp;·&nbsp; DB: <b>{_esc(dbname)}</b>
  &nbsp;·&nbsp; Schema: <b>{_esc(schema)}</b>
  &nbsp;·&nbsp; Generated: <b>{_esc(str(generated))}</b>
  &nbsp;·&nbsp; Mode: <span class="pill">{mode}</span>
</div>

<div class="grid">
  <div class="kpi"><div class="v">{len(tables)}</div>
    <div class="l">tables scanned</div></div>
  <div class="kpi"><div class="v">{len(stale)}</div>
    <div class="l">stale tables</div></div>
  <div class="kpi"><div class="v">{len(indexes)}</div>
    <div class="l">indexes tracked</div></div>
  <div class="kpi"><div class="v">{len(long_q)}</div>
    <div class="l">long queries (&gt; 5m)</div></div>
  <div class="kpi"><div class="v">{len(blocking)}</div>
    <div class="l">blocking pairs</div></div>
  <div class="kpi"><div class="v">{len(replicas)}</div>
    <div class="l">replicas</div></div>
</div>

<h2>🎯 AI Recommendations</h2>
<div class="card">{_rec_html(recs)}</div>

<h2>📦 Top tables by size</h2>
<div class="card">{_table_html(tables[:20], ['schemaname','table_name','total_pretty','n_live_tup','n_dead_tup','seq_scan','idx_scan'])}</div>

<h2>🧹 Tables not vacuumed / analyzed recently</h2>
<div class="card">{_table_html(stale[:20], ['schemaname','relname','last_vacuum','last_autovacuum','last_analyze','last_autoanalyze'])}</div>

<h2>📇 Index usage (lowest scans first)</h2>
<div class="card">{_table_html(indexes[:25], ['schemaname','table_name','index_name','idx_scan','idx_tup_read','idx_tup_fetch'])}</div>

<h2>⏱ Long-running queries</h2>
<div class="card">{_table_html(long_q[:20], ['pid','usename','datname','state','duration','query'])}</div>

<h2>🔒 Blocking sessions</h2>
<div class="card">{_table_html(blocking[:20], ['blocked_pid','blocked_duration','blocking_pid','blocking_duration','blocked_query'])}</div>

<h2>🌐 Replica status</h2>
<div class="card">{_table_html(replicas, ['client_addr','state','sync_state','sent_lsn','replay_lsn','replay_lag'])}</div>

<hr style="border-color:#334155;margin-top:32px" />
<div class="meta">Generated by the AI-Monitor · {_esc(str(generated))}</div>
</body>
</html>"""


async def build_perf_report(dbname: str = "postgres", target: str = None,
                              schema: str = "public") -> dict:
    """Gather the perf report, render HTML, save to static/reports/.

    `target` (optional): hostname or alias of a pgnode to use as the data
    source.  When None, `pg_ai._leader_node()` is used.
    `schema` (default "public"): filter big/stale/index/long/blocking
    queries to this schema.  Use "all" to disable filtering.

    Returns a dict with `ok, file, url, path, host, leader, dbname, schema,
    mode, kpis, generated_at` — the same shape callers used to receive
    from `_tool_generate_perf_report`, just as a real dict (not a JSON
    string).
    """
    if target:
        node = hosts_mod.find_host(target) or pg_ai._leader_node()
        report = await pg_ai.full_performance_report_for(node, dbname=dbname,
                                                        schema=schema)
    else:
        report = await pg_ai.full_performance_report(dbname=dbname, schema=schema)

    leader    = report.get("leader", "unknown")
    dbname    = report.get("dbname", dbname)
    schema    = report.get("schema", schema)
    generated = report.get("generated_at", time.strftime("%Y-%m-%d %H:%M:%S"))
    tables    = report.get("tables", [])
    stale     = report.get("stale_tables", report.get("stale", []))
    indexes   = report.get("indexes", [])
    long_q    = report.get("long_queries", report.get("long", []))
    blocking  = report.get("blocking", [])
    replicas  = report.get("replicas", [])
    in_recovery = report.get("in_recovery", False)
    recs      = report.get("recommendations", [])

    html = render_perf_html(report)
    schema_tag = "" if schema in ("all", "*", "") else f"-{schema}"
    fname = f"perf-{leader or 'cluster'}{schema_tag}-{time.strftime('%Y%m%d-%H%M%S')}.html"
    fname = re.sub(r"[^A-Za-z0-9._-]", "_", fname)
    static_reports_dir = os.path.join(os.path.dirname(__file__), "static",
                                      "reports")
    os.makedirs(static_reports_dir, exist_ok=True)
    out_path = os.path.join(static_reports_dir, fname)
    with open(out_path, "w", encoding="utf-8") as f:
        f.write(html)

    return {
        "ok": True,
        "file": fname,
        "url":  f"/static/reports/{fname}",
        "path": out_path,
        "host": report.get("host"),
        "leader": leader,
        "dbname": dbname,
        "schema": schema,
        "mode": "REPLICA" if in_recovery else "PRIMARY",
        "kpis": {
            "tables": len(tables),
            "stale_tables": len(stale),
            "indexes": len(indexes),
            "long_queries": len(long_q),
            "blocking": len(blocking),
            "replicas": len(replicas),
            "recommendations": len(recs),
        },
        "generated_at": generated,
    }


TOOL_DISPATCH: dict[str, Any] = {
    "list_pg_nodes":           _tool_list_pg_nodes,
    "patroni_status":          _tool_patroni_status,
    "patroni_failover":        _tool_patroni_failover,
    "haproxy_overview":        _tool_haproxy_overview,
    "run_pg_query":            _tool_run_pg_query,
    "pg_table_sizes":          _tool_pg_table_sizes,
    "pg_long_running_queries": _tool_pg_long_running_queries,
    "pg_blocking_sessions":    _tool_pg_blocking_sessions,
    "ai_recommendations":      _tool_ai_recommendations,
    "list_redis_nodes":        _tool_list_redis_nodes,
    "redis_cluster_info":      _tool_redis_cluster_info,
    "redis_master_replica":    _tool_redis_master_replica,
    "run_redis_cli":           _tool_run_redis_cli,
    "ssh_on_host":             _tool_ssh_on_host,
    "top_processes":           _tool_top_processes,
    # DBA action tools
    "pg_backup":               _tool_pg_backup,
    "pg_backup_all":           _tool_pg_backup_all,
    "pg_list_backups":         _tool_pg_list_backups,
    "pg_restore":              _tool_pg_restore,
    "create_database":         _tool_create_database,
    "create_schema":           _tool_create_schema,
    "create_table":            _tool_create_table,
    "create_index":            _tool_create_index,
    "insert_data":             _tool_insert_data,
    "vacuum_analyze":          _tool_vacuum_analyze,
    "explain_query":           _tool_explain_query,
    "generate_perf_report":    _tool_generate_perf_report,
}


# ---------------------------------------------------------------------------
# Agent loop
# ---------------------------------------------------------------------------

SYSTEM_PROMPT = """You are the AI assistant for the PostgreSQL / Redis / Patroni / HAProxy / Keepalived
cluster dashboard.  The cluster layout is:

  * 6 pgnodes (pgnode1..pgnode6) running PostgreSQL 17 under Patroni.
  * 2 haproxy load balancers (haproxy1, haproxy2) fronted by a Keepalived
    VIP at 192.168.50.150.
  * 3 Redis masters + 3 replicas + 1 sentinel setup (also on the pgnodes).

You have the following tools available.  Use them when the user asks
about the cluster state, performance, or asks you to perform an action.
For destructive actions (failover, restart, drop) you MUST confirm by
narrating what you are about to do before invoking the tool.

  list_pg_nodes            — list the 6 pgnodes + 2 haproxy nodes
  patroni_status           — current leader, replicas, lag, /cluster REST
  haproxy_overview         — VIP owner, port reachability, haproxy stats
  run_pg_query             — run a read-only SELECT on the current leader
  pg_table_sizes           — biggest tables on the leader
  pg_long_running_queries  — active queries over threshold_s
  pg_blocking_sessions     — block→blocker pairs
  ai_recommendations       — the rule engine's current recommendations
  list_redis_nodes         — Redis cluster nodes + state
  redis_cluster_info       — slot distribution, masters
  redis_master_replica     — replication state per node
  run_redis_cli            — run a read-only redis-cli command
  ssh_on_host              — run a shell command on a pgnode/haproxy node
  top_processes            — top processes across the whole cluster
  patroni_failover         — ⚠ DESTRUCTIVE: triggers a Patroni failover

Style: concise, friendly, use small tables or bullet points.  When the
user asks for cluster health, call `patroni_status` AND
`haproxy_overview` AND `ai_recommendations` in the same turn so you can
give a single coherent answer.
"""


class ChatAgent:
    def __init__(self, model: str = DEFAULT_MODEL):
        self.model = model
        self.ollama = OLLAMA_BASE_URL.rstrip("/")

    async def list_models(self) -> list[str]:
        try:
            async with httpx.AsyncClient(timeout=5) as c:
                r = await c.get(f"{self.ollama}/api/tags")
                r.raise_for_status()
                return sorted({m["name"] for m in r.json().get("models", [])})
        except Exception:
            return []

    async def _ollama_chat(self, messages: list[dict]) -> tuple[str, list[dict]]:
        """Call ollama /api/chat.  Returns (content, [tool_call_dicts])."""
        payload = {
            "model": self.model,
            "messages": messages,
            "stream": False,
        }
        # Only include `tools` for models that support it; otherwise
        # ollama returns 400 and the chat is dead.
        supports_tools = (
            self.model in TOOL_CAPABLE_MODELS
            or any(self.model.startswith(p) for p in TOOL_CAPABLE_MODELS)
        )
        if supports_tools:
            payload["tools"] = TOOL_CATALOG
        async with httpx.AsyncClient(timeout=REQUEST_TIMEOUT * 2) as c:
            r = await c.post(
                f"{self.ollama}/api/chat",
                json=payload,
            )
            # Defensive fallback: if ollama rejects `tools` with 400 (model
            # capability mismatch, old ollama build, etc.) retry once
            # without the tools array so the chat still answers.
            if r.status_code == 400 and "tools" in payload:
                payload.pop("tools", None)
                r = await c.post(
                    f"{self.ollama}/api/chat",
                    json=payload,
                )
            r.raise_for_status()
            data = r.json()
        msg = data.get("message", {}) or {}
        content = (msg.get("content") or "").strip()
        calls: list[dict] = []
        # Ollama native tool calls
        for c in (msg.get("tool_calls") or []):
            fn = (c or {}).get("function", {}) if isinstance(c, dict) else {}
            name = fn.get("name", "")
            raw  = fn.get("arguments", {})
            if isinstance(raw, str):
                try:    args = json.loads(raw)
                except json.JSONDecodeError: args = {"raw": raw}
            else:   args = raw or {}
            if name:
                calls.append({"name": name, "arguments": args})
        # Fallback: scan content for a tool_call JSON object
        if not calls and content:
            for tag_open, tag_close in (("<tool_call>", "</tool_call>"),
                                        ("<tool_call>", "</tool_call>")):
                m = re.search(re.escape(tag_open) + r"\s*(\{.*?\})\s*" + re.escape(tag_close),
                              content, re.DOTALL)
                if m:
                    try:
                        obj = json.loads(m.group(1))
                    except json.JSONDecodeError:
                        obj = None
                    if isinstance(obj, dict) and "name" in obj:
                        calls.append({"name": obj["name"],
                                      "arguments": obj.get("arguments", {}) or {}})
                        break
            if not calls:
                obj = self._extract_json_call(content)
                if obj:
                    calls.append(obj)
        return content, calls

    def _extract_json_call(self, content: str) -> Optional[dict]:
        """Find the first JSON object in content that looks like a tool call.

        Walks the string tracking brace depth, tries to json.loads each
        balanced object, and returns the first one that has a "name" key.
        Skips objects with comments, stray text, etc.
        """
        depth = 0
        start = -1
        for i, ch in enumerate(content):
            if ch == "{":
                if depth == 0:
                    start = i
                depth += 1
            elif ch == "}":
                depth -= 1
                if depth == 0 and start != -1:
                    snippet = content[start:i + 1]
                    try:
                        obj = json.loads(snippet)
                    except json.JSONDecodeError:
                        start = -1
                        continue
                    if isinstance(obj, dict) and "name" in obj:
                        args = obj.get("arguments", {}) or {}
                        return {"name": obj["name"], "arguments": args}
                    start = -1
        return None

    async def run(self, user_message: str, history: Optional[list[dict]] = None) -> dict:
        """Single-turn ReAct agent.  history is a list of {role, content}
        dicts (previous turns); the new user_message is appended.
        """
        messages: list[dict] = [{"role": "system", "content": SYSTEM_PROMPT}]
        if history:
            for h in history[-6:]:  # keep last 6 turns
                if h.get("role") in ("user", "assistant") and h.get("content"):
                    messages.append({"role": h["role"], "content": h["content"]})
        messages.append({"role": "user", "content": user_message})

        tool_calls_made: list[dict] = []
        tool_results: list[dict] = []
        final_text = ""
        for step in range(MAX_STEPS):
            try:
                content, calls = await self._ollama_chat(messages)
            except httpx.HTTPError as e:
                return {
                    "reply": f"❌ Ollama request failed: {e}",
                    "tool_calls": tool_calls_made,
                    "tool_results": tool_results,
                    "model": self.model,
                }
            if not calls:
                final_text = content
                break
            # Run each tool call.  The assistant message records what the
            # model wanted; the tool message records the result.
            tool_text = content or "(calling tool…)"
            messages.append({"role": "assistant", "content": tool_text})
            for call in calls:
                name = call.get("name", "")
                args = call.get("arguments", {}) or {}
                tool_calls_made.append({"name": name, "arguments": args})
                fn = TOOL_DISPATCH.get(name)
                if not fn:
                    result = json.dumps({"error": f"unknown tool: {name}"})
                else:
                    try:
                        result = await fn(args)
                    except Exception as e:
                        result = json.dumps({
                            "error": f"{type(e).__name__}: {e}",
                            "trace": traceback.format_exc()[-1500:],
                        })
                tool_results.append({"name": name, "result": result[:8000]})
                messages.append({
                    "role": "tool",
                    "content": f"<<result of {name}>>\n{result}",
                })
        else:
            final_text = (final_text or
                          "I reached the maximum number of tool steps without forming a final answer. "
                          "Please refine your question.")
        return {
            "reply": final_text,
            "tool_calls": tool_calls_made,
            "tool_results": tool_results,
            "model": self.model,
            "steps": step + 1,
        }


# Eager default agent (lazily rebound if the request specifies a model)
_default_agent: Optional[ChatAgent] = None


def get_agent(model: Optional[str] = None) -> ChatAgent:
    global _default_agent
    if model and model != (_default_agent.model if _default_agent else None):
        return ChatAgent(model=model)
    if _default_agent is None:
        _default_agent = ChatAgent()
    return _default_agent
