"""Lightweight Redis Cluster client for the dashboard.

Reads dashboard/redis_cluster.json for node list and exposes simple
helpers that return dicts ready to be JSON-serialised. Uses the official
redis-py `RedisCluster` client under the hood, with a per-call socket
timeout so a slow node doesn't block the dashboard.
"""
from __future__ import annotations

import json
import os
import time
from typing import Any, Optional

import redis
from redis.cluster import RedisCluster


TOPOLOGY_PATH = os.path.join(os.path.dirname(__file__), "redis_cluster.json")

# How long any single Redis call is allowed to take (seconds)
DEFAULT_TIMEOUT = 2.0


def _load_topology() -> dict:
    with open(TOPOLOGY_PATH) as f:
        return json.load(f)


def all_nodes() -> list[dict]:
    return _load_topology()["nodes"]


def master_nodes() -> list[dict]:
    return [n for n in all_nodes() if n["role"] == "master"]


def _client_for(host: str, port: int, timeout: float = DEFAULT_TIMEOUT) -> RedisCluster:
    """A single-node 'cluster client' (we point it at one node, it discovers
    the rest if it can). For per-node stats we want a plain StrictRedis
    so we hit the node directly without redirects."""
    return redis.Redis(
        host=host,
        port=port,
        socket_timeout=timeout,
        socket_connect_timeout=timeout,
        decode_responses=True,
    )


def run_cli(host: str, port: int, cmd: str, timeout: float = 5.0) -> str:
    """Run a single redis-cli-style command on (host, port) and return
    the raw result as a string.  The command must already be split into
    a list of tokens (caller responsibility)."""
    r = _client_for(host, port, timeout=timeout)
    parts = cmd.split()
    if not parts:
        return ""
    raw = r.execute_command(*parts)
    if isinstance(raw, (list, tuple)):
        return "\n".join(str(x) for x in raw)
    if isinstance(raw, bytes):
        return raw.decode(errors="replace")
    return str(raw)


def cluster_info() -> dict[str, Any]:
    """Read CLUSTER INFO from the first master and return parsed fields."""
    masters = master_nodes()
    if not masters:
        return {"ok": False, "error": "no masters in topology"}
    m = masters[0]
    try:
        r = _client_for(m["host"], m["port"])
        raw = r.execute_command("CLUSTER", "INFO")
        # Some versions return bytes; client decodes already
        if isinstance(raw, bytes):
            raw = raw.decode()
        info = {}
        for line in raw.splitlines():
            if ":" in line:
                k, v = line.split(":", 1)
                info[k.strip()] = v.strip()
        return {"ok": True, "host": m["host"], "port": m["port"], "info": info}
    except Exception as e:
        return {"ok": False, "error": f"{type(e).__name__}: {e}"}


def cluster_nodes() -> list[dict[str, Any]]:
    """Return parsed CLUSTER NODES from the first master."""
    masters = master_nodes()
    if not masters:
        return []
    m = masters[0]
    try:
        r = _client_for(m["host"], m["port"])
        raw = r.execute_command("CLUSTER", "NODES")
        if isinstance(raw, bytes):
            raw = raw.decode()
    except Exception as e:
        return [{"error": f"{type(e).__name__}: {e}"}]

    nodes = []
    for line in raw.splitlines():
        parts = line.split()
        if len(parts) < 8:
            continue
        node_id, addr, flags, master_id, ping, pong, epoch, slots_field = parts[:8]
        host_port = addr.split("@")[0]
        host, _, port = host_port.partition(":")
        is_master = "master" in flags
        is_self   = "myself" in flags
        is_fail   = "fail" in flags
        slot_ranges = []
        remaining = parts[8:] if len(parts) > 8 else []
        # Slot ranges are numeric ranges/singletons; link state strings (e.g. "connected")
        # are text and belong to the 9th field, NOT to slot ranges.
        if slots_field not in ("-", ""):
            # 9th field is the link state (e.g. "connected" or "disconnected") — only present
            # if there are NO slot ranges.  Strip it from consideration when computing slots.
            if slots_field.isdigit() or "-" in slots_field:
                slot_tokens = [slots_field] + [t for t in remaining if t.isdigit() or "-" in t]
            else:
                slot_tokens = [t for t in remaining if t.isdigit() or "-" in t]
        else:
            slot_tokens = [t for t in remaining if t.isdigit() or "-" in t]
        for s in slot_tokens:
            if "-" in s:
                a, b = s.split("-")
                slot_ranges.append({"start": int(a), "end": int(b), "count": int(b) - int(a) + 1})
            elif s.isdigit():
                slot_ranges.append({"start": int(s), "end": int(s), "count": 1})
        # 9th field is the link state
        link_state = parts[8] if len(parts) >= 9 and not (parts[8].isdigit() or "-" in parts[8]) else ""
        nodes.append({
            "id": node_id,
            "host": host,
            "port": int(port) if port.isdigit() else 0,
            "flags": flags,
            "role": "master" if is_master else ("self" if is_self else "slave"),
            "is_fail": is_fail,
            "is_self": is_self,
            "master_id": master_id if master_id != "-" else None,
            "link_state": link_state,
            "slots": slot_ranges,
            "slot_count": sum(s["count"] for s in slot_ranges),
        })
    return nodes


def per_node_stats() -> list[dict[str, Any]]:
    """DBSIZE, INFO server/memory/clients, and per-master slot count for each node."""
    topology = all_nodes()
    out = []
    for n in topology:
        host, port = n["host"], n["port"]
        entry = {
            "name": n["name"],
            "host": host,
            "port": port,
            "role": n["role"],
            "replica_of": n.get("replica_of"),
            "dbsize": None,
            "ping_ms": None,
            "version": None,
            "uptime_seconds": None,
            "connected_clients": None,
            "used_memory_human": None,
            "used_memory_bytes": None,
            "used_memory_peak_human": None,
            "used_memory_peak_bytes": None,
            "mem_fragmentation_ratio": None,
            "keyspace_hits": 0,
            "keyspace_misses": 0,
            "hit_rate_percent": None,
            "total_commands_processed": 0,
            "instantaneous_ops_per_sec": 0,
            "expired_keys": 0,
            "evicted_keys": 0,
            "role_runtime": None,
            "ok": False,
            "error": None,
        }
        try:
            r = _client_for(host, port, timeout=1.5)
            t0 = time.perf_counter()
            entry["dbsize"] = r.dbsize()
            entry["ping_ms"] = round((time.perf_counter() - t0) * 1000, 2)
            info = r.info()
            entry["version"] = info.get("redis_version")
            entry["uptime_seconds"] = info.get("uptime_in_seconds")
            entry["connected_clients"] = info.get("connected_clients")
            entry["used_memory_human"] = info.get("used_memory_human")
            entry["used_memory_bytes"] = info.get("used_memory")
            entry["used_memory_peak_human"] = info.get("used_memory_peak_human")
            entry["used_memory_peak_bytes"] = info.get("used_memory_peak")
            entry["mem_fragmentation_ratio"] = info.get("mem_fragmentation_ratio")
            entry["total_commands_processed"] = info.get("total_commands_processed", 0)
            entry["instantaneous_ops_per_sec"] = info.get("instantaneous_ops_per_sec", 0)
            entry["expired_keys"] = info.get("expired_keys", 0)
            entry["evicted_keys"] = info.get("evicted_keys", 0)
            entry["role_runtime"] = info.get("role")
            stats = info.get("stats") or info
            entry["keyspace_hits"]   = stats.get("keyspace_hits", 0)
            entry["keyspace_misses"] = stats.get("keyspace_misses", 0)
            hits, misses = entry["keyspace_hits"], entry["keyspace_misses"]
            total = hits + misses
            entry["hit_rate_percent"] = round(hits / total * 100, 2) if total else None
            entry["ok"] = True
        except Exception as e:
            entry["error"] = f"{type(e).__name__}: {e}"
        out.append(entry)
    return out


def slot_distribution(nodes: list[dict]) -> list[dict]:
    """Return only master nodes with their slot counts (for the pie chart)."""
    out = []
    for n in nodes:
        if n.get("role") != "master":
            continue
        sc = n.get("slot_count")
        if sc is None:
            continue
        # Use the node id's last 6 chars as a label, or fall back to host:port
        label = n.get("id", "")[:6] or f"{n.get('host')}:{n.get('port')}"
        out.append({
            "name":  label,
            "host":  n.get("host"),
            "port":  n.get("port"),
            "slots": sc,
        })
    return out


# =========================================================================
# Extended monitoring helpers
# =========================================================================

def _safe_info_sections(host: str, port: int, *sections: str) -> dict:
    """Run INFO <section> ... against one node, returning a merged dict of
    top-level keys (redis-py flattens sections)."""
    out: dict = {}
    try:
        r = _client_for(host, port, timeout=1.5)
        for s in sections:
            try:
                data = r.info(s)
                if isinstance(data, dict):
                    out.update(data)
            except Exception:
                data = r.info()
                if isinstance(data, dict):
                    out.update(data)
                break
    except Exception as e:
        out["__error__"] = f"{type(e).__name__}: {e}"
    return out


def _parse_replication_slaves(repl: dict) -> list[dict]:
    """slave0=ip=...,port=...,state=...  lines are unindexed 'key=value' comma lists."""
    slaves = []
    for k, v in repl.items():
        if not k.startswith("slave"):
            continue
        if not isinstance(v, str):
            # redis-py returns slave0 as a structured dict on some versions
            if isinstance(v, dict):
                slaves.append({kk: str(vv) for kk, vv in v.items()})
            continue
        d = {}
        for tok in v.split(","):
            if "=" in tok:
                kk, vv = tok.split("=", 1)
                d[kk.strip()] = vv.strip()
        slaves.append(d)
    return slaves


def master_replica_info() -> dict[str, Any]:
    """Per-node replication details: master/replica role, link status, offset,
    lag, sync state, backlog size, connected-slaves count, network IO,
    commands/sec, hit/miss, evictions, expired keys, memory, CPU."""
    topology = all_nodes()
    nodes_out = []
    totals = {
        "masters": 0, "replicas": 0, "replicas_up": 0, "replicas_down": 0,
        "max_lag_seconds": 0, "avg_lag_seconds": 0, "total_evicted": 0,
        "total_expired": 0, "total_commands": 0, "total_hits": 0,
        "total_misses": 0, "total_net_input_bytes": 0, "total_net_output_bytes": 0,
    }
    lags = []
    for n in topology:
        host, port = n["host"], n["port"]
        entry = {
            "name": n["name"], "host": host, "port": port,
            "role": n["role"], "replica_of": n.get("replica_of"),
            # Replication
            "master_link_status": None,
            "master_last_io_seconds_ago": None,
            "slave_repl_offset": None,
            "master_repl_offset": None,
            "second_repl_offset": None,
            "replication_lag_seconds": None,
            "sync_full": None,
            "sync_partial_ok": None,
            "sync_partial_err": None,
            "master_sync_in_progress": None,
            "repl_backlog_active": None,
            "repl_backlog_size": None,
            "repl_backlog_histlen": None,
            "connected_replicas": 0,
            "replicas_detail": [],
            "master_failover_state": None,
            # Server / traffic
            "commands_per_sec": 0,
            "keyspace_hits": 0, "keyspace_misses": 0, "hit_rate_percent": None,
            "evicted_keys": 0, "expired_keys": 0,
            "total_commands_processed": 0,
            "instantaneous_input_kbps": 0, "instantaneous_output_kbps": 0,
            "total_net_input_bytes": 0, "total_net_output_bytes": 0,
            "connected_clients": 0, "blocked_clients": 0,
            # Memory / CPU
            "used_memory_bytes": 0, "used_memory_human": "0B",
            "used_cpu_sys": 0.0, "used_cpu_user": 0.0,
            "ok": False, "error": None,
        }
        try:
            r = _client_for(host, port, timeout=1.5)
            info  = r.info()
            repl  = r.info("replication") or {}
            stats = r.info("stats") or {}
            cpu   = r.info("cpu") or {}
            clients = r.info("clients") or {}

            entry["master_link_status"]         = repl.get("master_link_status")
            entry["master_last_io_seconds_ago"] = repl.get("master_last_io_seconds_ago")
            entry["slave_repl_offset"]          = repl.get("slave_repl_offset")
            entry["master_repl_offset"]         = repl.get("master_repl_offset")
            entry["second_repl_offset"]         = repl.get("second_repl_offset")
            entry["sync_full"]                  = repl.get("sync_full")
            entry["sync_partial_ok"]            = repl.get("sync_partial_ok")
            entry["sync_partial_err"]            = repl.get("sync_partial_err")
            entry["master_sync_in_progress"]    = repl.get("master_sync_in_progress")
            entry["repl_backlog_active"]        = repl.get("repl_backlog_active")
            entry["repl_backlog_size"]          = repl.get("repl_backlog_size")
            entry["repl_backlog_histlen"]       = repl.get("repl_backlog_histlen")
            entry["master_failover_state"]      = repl.get("master_failover_state") or info.get("master_failover_state")

            slaves = _parse_replication_slaves(repl)
            entry["replicas_detail"]  = slaves
            entry["connected_replicas"] = repl.get("connected_slaves") or len(slaves)

            if repl.get("role") == "slave":
                lag = repl.get("master_last_io_seconds_ago")
                entry["replication_lag_seconds"] = lag
                if lag is not None:
                    try: lags.append(int(lag))
                    except: pass

            entry["commands_per_sec"]          = int(info.get("instantaneous_ops_per_sec") or 0)
            entry["keyspace_hits"]             = int(stats.get("keyspace_hits", 0) or 0)
            entry["keyspace_misses"]           = int(stats.get("keyspace_misses", 0) or 0)
            entry["evicted_keys"]              = int(stats.get("evicted_keys", 0) or 0)
            entry["expired_keys"]              = int(stats.get("expired_keys", 0) or 0)
            entry["total_commands_processed"]  = int(stats.get("total_commands_processed", 0) or 0)
            entry["instantaneous_input_kbps"]  = float(str(info.get("instantaneous_input_kbps") or "0").rstrip("%") or 0)
            entry["instantaneous_output_kbps"] = float(str(info.get("instantaneous_output_kbps") or "0").rstrip("%") or 0)
            entry["total_net_input_bytes"]     = int(stats.get("total_net_input_bytes", 0) or 0)
            entry["total_net_output_bytes"]    = int(stats.get("total_net_output_bytes", 0) or 0)
            entry["connected_clients"]         = int(clients.get("connected_clients", info.get("connected_clients", 0)) or 0)
            entry["blocked_clients"]           = int(clients.get("blocked_clients", info.get("blocked_clients", 0)) or 0)
            entry["used_memory_bytes"]         = int(info.get("used_memory", 0) or 0)
            entry["used_memory_human"]         = info.get("used_memory_human", "0B")
            entry["used_cpu_sys"]              = float(str(info.get("used_cpu_sys") or "0").rstrip("%") or 0)
            entry["used_cpu_user"]             = float(str(info.get("used_cpu_user") or "0").rstrip("%") or 0)

            hits, misses = entry["keyspace_hits"], entry["keyspace_misses"]
            tot = hits + misses
            entry["hit_rate_percent"] = round(hits / tot * 100, 2) if tot else None
            entry["ok"] = True
        except Exception as e:
            entry["error"] = f"{type(e).__name__}: {e}"

        nodes_out.append(entry)
        if entry["role"] == "master":
            totals["masters"] += 1
            totals["total_net_input_bytes"]  += entry["total_net_input_bytes"]
            totals["total_net_output_bytes"] += entry["total_net_output_bytes"]
        else:
            totals["replicas"] += 1
            if entry["master_link_status"] == "up":
                totals["replicas_up"] += 1
            else:
                totals["replicas_down"] += 1
        totals["total_evicted"]  += entry["evicted_keys"]
        totals["total_expired"]  += entry["expired_keys"]
        totals["total_commands"] += entry["total_commands_processed"]
        totals["total_hits"]     += entry["keyspace_hits"]
        totals["total_misses"]   += entry["keyspace_misses"]

    if lags:
        totals["max_lag_seconds"] = max(lags)
        totals["avg_lag_seconds"] = round(sum(lags) / len(lags), 2)
    return {"ok": True, "nodes": nodes_out, "totals": totals}


def server_info() -> dict[str, Any]:
    """General Redis server monitoring: CPU, memory, maxmemory %, fragmentation,
    persistence (RDB/AOF), last save, fork time, slowlog, network bandwidth,
    clients, blocked clients, latency."""
    topology = all_nodes()
    nodes_out = []
    totals = {
        "total_memory_bytes": 0, "max_memory_bytes": 0,
        "max_memory_percent_used": 0.0,
        "max_fragmentation_ratio": 0.0,
        "total_connections": 0, "total_blocked_clients": 0,
        "total_slowlog": 0,
    }
    for n in topology:
        host, port = n["host"], n["port"]
        entry = {
            "name": n["name"], "host": host, "port": port, "role": n["role"],
            "version": None, "uptime_seconds": None, "uptime_days": None,
            "os": None, "process_id": None,
            "used_cpu_sys": 0.0, "used_cpu_user": 0.0,
            "used_cpu_sys_children": 0.0, "used_cpu_user_children": 0.0,
            "used_memory_bytes": 0, "used_memory_human": "0B",
            "used_memory_peak_bytes": 0, "used_memory_peak_human": "0B",
            "used_memory_rss_bytes": 0,
            "used_memory_dataset_perc": 0.0,
            "mem_fragmentation_ratio": 0.0,
            "maxmemory_bytes": 0, "maxmemory_human": "0B",
            "maxmemory_policy": None, "maxmemory_percent_used": 0.0,
            "rdb_last_save_time": None, "rdb_last_save_time_iso": None,
            "rdb_last_bgsave_status": None, "rdb_last_bgsave_time_sec": -1,
            "rdb_changes_since_last_save": 0, "rdb_bgsave_in_progress": 0,
            "aof_enabled": 0, "aof_last_rewrite_time_sec": -1,
            "aof_last_bgrewrite_status": None, "aof_rewrite_in_progress": 0,
            "latest_fork_usec": 0, "loading": 0,
            "instantaneous_input_kbps": 0, "instantaneous_output_kbps": 0,
            "total_net_input_bytes": 0, "total_net_output_bytes": 0,
            "connected_clients": 0, "blocked_clients": 0,
            "maxclients": 0, "tracking_clients": 0,
            "rejected_connections": 0, "total_connections_received": 0,
            "slowlog_length": 0,
            "ok": False, "error": None,
        }
        try:
            r = _client_for(host, port, timeout=1.5)
            # Full INFO: in redis 6.x INFO returns all top-level fields flattened
            info = r.info()
            entry["version"]        = info.get("redis_version")
            entry["uptime_seconds"] = info.get("uptime_in_seconds")
            entry["uptime_days"]    = info.get("uptime_in_days")
            entry["os"]             = info.get("os")
            entry["process_id"]     = info.get("process_id")

            entry["used_cpu_sys"]            = float(str(info.get("used_cpu_sys") or "0").rstrip("%") or 0)
            entry["used_cpu_user"]           = float(str(info.get("used_cpu_user") or "0").rstrip("%") or 0)
            entry["used_cpu_sys_children"]   = float(str(info.get("used_cpu_sys_children") or "0").rstrip("%") or 0)
            entry["used_cpu_user_children"]  = float(str(info.get("used_cpu_user_children") or "0").rstrip("%") or 0)

            entry["used_memory_bytes"]         = int(info.get("used_memory", 0) or 0)
            entry["used_memory_human"]         = info.get("used_memory_human", "0B")
            entry["used_memory_peak_bytes"]    = int(info.get("used_memory_peak", 0) or 0)
            entry["used_memory_peak_human"]    = info.get("used_memory_peak_human", "0B")
            entry["used_memory_rss_bytes"]     = int(info.get("used_memory_rss", 0) or 0)
            entry["used_memory_dataset_perc"]  = float(str(info.get("used_memory_dataset_perc", "0")).rstrip("%") or 0)
            entry["mem_fragmentation_ratio"]   = float(str(info.get("mem_fragmentation_ratio") or "0").rstrip("%") or 0)
            entry["maxmemory_bytes"]           = int(info.get("maxmemory", 0) or 0)
            entry["maxmemory_human"]         = info.get("maxmemory_human", "0B")
            entry["maxmemory_policy"]        = info.get("maxmemory_policy")
            if entry["maxmemory_bytes"] > 0 and entry["used_memory_bytes"] > 0:
                entry["maxmemory_percent_used"] = round(entry["used_memory_bytes"] / entry["maxmemory_bytes"] * 100, 2)

            entry["rdb_last_save_time"]         = info.get("rdb_last_save_time")
            entry["rdb_last_save_time_iso"]     = info.get("rdb_last_save_time")
            entry["rdb_last_bgsave_status"]     = info.get("rdb_last_bgsave_status")
            entry["rdb_last_bgsave_time_sec"]   = int(info.get("rdb_last_bgsave_time_sec", -1) or -1)
            entry["rdb_changes_since_last_save"]= int(info.get("rdb_changes_since_last_save", 0) or 0)
            entry["rdb_bgsave_in_progress"]     = int(info.get("rdb_bgsave_in_progress", 0) or 0)
            entry["aof_enabled"]                = int(info.get("aof_enabled", 0) or 0)
            entry["aof_last_rewrite_time_sec"]  = int(info.get("aof_last_rewrite_time_sec", -1) or -1)
            entry["aof_last_bgrewrite_status"]  = info.get("aof_last_bgrewrite_status")
            entry["aof_rewrite_in_progress"]    = int(info.get("aof_rewrite_in_progress", 0) or 0)
            entry["latest_fork_usec"]           = int(info.get("latest_fork_usec", 0) or 0)
            entry["loading"]                    = int(info.get("loading", 0) or 0)

            entry["instantaneous_input_kbps"]   = float(str(info.get("instantaneous_input_kbps") or "0").rstrip("%") or 0)
            entry["instantaneous_output_kbps"]  = float(str(info.get("instantaneous_output_kbps") or "0").rstrip("%") or 0)
            entry["total_net_input_bytes"]      = info.get("total_net_input_bytes", 0) or 0
            entry["total_net_output_bytes"]     = info.get("total_net_output_bytes", 0) or 0
            entry["connected_clients"]          = int(info.get("connected_clients", 0) or 0)
            entry["blocked_clients"]            = int(info.get("blocked_clients", 0) or 0)
            entry["maxclients"]                 = int(info.get("maxclients", 0) or 0)
            entry["tracking_clients"]           = int(info.get("tracking_clients", 0) or 0)
            entry["rejected_connections"]       = int(info.get("rejected_connections", 0) or 0)
            entry["total_connections_received"] = int(info.get("total_connections_received", 0) or 0)
            entry["slowlog_length"]             = r.slowlog_len()
            entry["ok"] = True
        except Exception as e:
            entry["error"] = f"{type(e).__name__}: {e}"
            entry["ok"] = True
        except Exception as e:
            entry["error"] = f"{type(e).__name__}: {e}"

        nodes_out.append(entry)
        totals["total_memory_bytes"]     += entry["used_memory_bytes"]
        if entry["maxmemory_bytes"] > 0:
            totals["max_memory_bytes"]    += entry["maxmemory_bytes"]
        if entry["maxmemory_percent_used"] > totals["max_memory_percent_used"]:
            totals["max_memory_percent_used"] = entry["maxmemory_percent_used"]
        if entry["mem_fragmentation_ratio"] > totals["max_fragmentation_ratio"]:
            totals["max_fragmentation_ratio"] = entry["mem_fragmentation_ratio"]
        totals["total_connections"]     += entry["total_connections_received"]
        totals["total_blocked_clients"] += entry["blocked_clients"]
        totals["total_slowlog"]         += entry["slowlog_length"]
    return {"ok": True, "nodes": nodes_out, "totals": totals}


def cluster_bus_info() -> dict[str, Any]:
    """Cluster bus stats from CLUSTER INFO + CLUSTER NODES parsing.

    Reported: cluster state, node role, hash slot distribution, shard health,
    node availability, failover events, migrating/importing slots,
    cluster messages sent/received, cluster bus ping latency."""
    masters = master_nodes()
    if not masters:
        return {"ok": False, "error": "no masters in topology"}
    out = {"ok": True, "per_node": [], "totals": {}, "migrating": [],
           "importing": [], "fail_events": [], "node_availability": [],
           "nodes_up": 0, "nodes_down": 0}
    totals = {
        "messages_sent": 0, "messages_received": 0,
        "ping_sent": 0, "pong_sent": 0, "meet_received": 0,
        "ping_received": 0, "pong_received": 0,
        "migrating_slots": 0, "importing_slots": 0,
        "fail_nodes": 0, "slots_assigned": 0, "slots_pfail": 0, "slots_fail": 0,
    }
    seen_mig_imp = set()
    for n in masters:
        host, port = n["host"], n["port"]
        try:
            r = _client_for(host, port, timeout=1.5)
            raw = r.execute_command("CLUSTER", "INFO")
            if isinstance(raw, bytes): raw = raw.decode()
            info = {}
            for line in raw.splitlines():
                if ":" in line:
                    k, v = line.split(":", 1)
                    info[k.strip()] = v.strip()
            node_entry = {
                "name": n["name"], "host": host, "port": port,
                "cluster_state": info.get("cluster_state"),
                "cluster_size": int(info.get("cluster_size") or 0),
                "cluster_known_nodes": int(info.get("cluster_known_nodes") or 0),
                "cluster_current_epoch": int(info.get("cluster_current_epoch") or 0),
                "cluster_slots_assigned": int(info.get("cluster_slots_assigned") or 0),
                "cluster_slots_ok":      int(info.get("cluster_slots_ok") or 0),
                "cluster_slots_pfail":   int(info.get("cluster_slots_pfail") or 0),
                "cluster_slots_fail":    int(info.get("cluster_slots_fail") or 0),
                "cluster_stats_messages_sent":     int(info.get("cluster_stats_messages_sent") or 0),
                "cluster_stats_messages_received": int(info.get("cluster_stats_messages_received") or 0),
                "cluster_stats_messages_ping_sent":     int(info.get("cluster_stats_messages_ping_sent") or 0),
                "cluster_stats_messages_pong_sent":     int(info.get("cluster_stats_messages_pong_sent") or 0),
                "cluster_stats_messages_meet_received": int(info.get("cluster_stats_messages_meet_received") or 0),
                "cluster_stats_messages_ping_received": int(info.get("cluster_stats_messages_ping_received") or 0),
                "cluster_stats_messages_pong_received": int(info.get("cluster_stats_messages_pong_received") or 0),
            }
            out["per_node"].append(node_entry)
            for k, v in [
                ("cluster_stats_messages_sent", "messages_sent"),
                ("cluster_stats_messages_received", "messages_received"),
                ("cluster_stats_messages_ping_sent", "ping_sent"),
                ("cluster_stats_messages_pong_sent", "pong_sent"),
                ("cluster_stats_messages_meet_received", "meet_received"),
                ("cluster_stats_messages_ping_received", "ping_received"),
                ("cluster_stats_messages_pong_received", "pong_received"),
                ("cluster_slots_assigned", "slots_assigned"),
                ("cluster_slots_pfail", "slots_pfail"),
                ("cluster_slots_fail", "slots_fail"),
            ]:
                totals[v] += node_entry[k]
        except Exception as e:
            out["per_node"].append({"name": n["name"], "host": host, "port": port,
                                    "ok": False, "error": f"{type(e).__name__}: {e}"})

    # Scan CLUSTER NODES from first master (single source of truth for topology)
    try:
        r = _client_for(masters[0]["host"], masters[0]["port"], timeout=1.5)
        raw = r.execute_command("CLUSTER", "NODES")
        if isinstance(raw, bytes): raw = raw.decode()
        for line in raw.splitlines():
            parts = line.split()
            if len(parts) < 8: continue
            node_id, addr, flags, master_id, ping, pong, epoch, slots_field = parts[:8]
            host_port = addr.split("@")[0]
            host, _, port = host_port.partition(":")
            is_master = "master" in flags
            is_fail   = "fail" in flags
            is_handshake = "handshake" in flags
            link_state = parts[8] if len(parts) >= 9 and not (parts[8].isdigit() or "-" in parts[8]) else ""
            # Bus ping latency proxy: ping field (in ms)
            try: ping_ms = int(ping)
            except: ping_ms = 0
            out["node_availability"].append({
                "id": node_id[:12], "addr": addr.split("@")[0],
                "role": "master" if is_master else "replica",
                "is_fail": is_fail, "is_handshake": is_handshake,
                "is_self": "myself" in flags,
                "link_state": link_state,
                "bus_ping_ms": ping_ms,
            })
            if is_fail:
                totals["fail_nodes"] += 1
                out["fail_events"].append({"fail_node_id": node_id, "fail_addr": addr})
            # migrating/importing slots: tokens like [5461->-<dst-id>] in fields after 8
            for tok in parts[8:]:
                if tok.startswith("[") and "->" in tok:
                    inner = tok.strip("[]")
                    if inner.startswith("-"):
                        # importing slot from src node id
                        src = inner[1:]
                        a, b = (parts[8].split("-") if "-" in parts[8] else (parts[8], parts[8]))
                    else:
                        a, _, b = inner.partition("-")
                        a2, _, b2 = b.partition("-")  # in case "start-end->dst"
                        b = b2
                        src = ""
                        # tokens look like "5461-5462-><node-id>"
                        try:
                            slot_part, dst = tok.strip("[]").split("->", 1)
                            a, _, b = slot_part.partition("-")
                        except ValueError:
                            continue
                    key = (a, b, tok)
                    if key in seen_mig_imp: continue
                    seen_mig_imp.add(key)
                    if "->" in tok and inner.startswith("-"):
                        totals["importing_slots"] += 1
                        out["importing"].append({"slot_start": int(a), "slot_end": int(b), "from_node_id": src})
                    else:
                        totals["migrating_slots"] += 1
                        out["migrating"].append({"slot_start": int(a), "slot_end": int(b), "to_node_id": tok.split("->",1)[1].rstrip("]")})
        out["nodes_up"]   = sum(1 for x in out["node_availability"] if not x["is_fail"])
        out["nodes_down"] = sum(1 for x in out["node_availability"] if x["is_fail"])
    except Exception as e:
        out["node_availability_error"] = f"{type(e).__name__}: {e}"
    out["totals"] = totals
    return out


def sentinel_info() -> dict[str, Any]:
    """Try to talk to a Redis Sentinel on the default port (26379) on the
    first master host.  Returns graceful empty when Sentinel isn't running.

    Reported: master health, replica health, quorum, failover state, leader
    epoch, sentinel count, last hello ms, down-after-milliseconds,
    failover-timeout."""
    masters = master_nodes()
    if not masters:
        return {"ok": False, "error": "no masters in topology"}
    m = masters[0]
    candidates = [26379, 26380, 26381, 26382, 26383, 26384, 26739, 26740]
    sentinel = None
    sentinel_port = None
    for p in candidates:
        try:
            r = redis.Redis(host=m["host"], port=p, socket_timeout=0.7,
                            socket_connect_timeout=0.7, decode_responses=True)
            pong = r.execute_command("PING")
            if isinstance(pong, bytes): pong = pong.decode()
            if pong.lower() == "pong":
                sentinel = r
                sentinel_port = p
                break
        except Exception:
            continue
    if sentinel is None:
        return {
            "ok": False, "sentinel_running": False,
            "error": "Sentinel is not running on any of: " + ", ".join(str(p) for p in candidates),
            "masters": [], "replicas": [], "quorum": None,
            "failover_timeout": None, "down_after_milliseconds": None,
            "sentinel_count": 0, "leader_election_state": None,
            "last_heartbeat_ms": None, "master_health": None,
            "replica_health": [],
        }
    out = {"ok": True, "sentinel_running": True, "sentinel_host": m["host"],
           "sentinel_port": sentinel_port, "masters": [], "replicas": [],
           "quorum": None, "failover_timeout": None,
           "down_after_milliseconds": None, "sentinel_count": 0,
           "leader_election_state": None, "last_heartbeat_ms": None,
           "master_health": None, "replica_health": []}
    try:
        masters_raw = sentinel.execute_command("SENTINEL", "MASTERS") or []
        for entry in masters_raw:
            d = {}
            for i in range(0, len(entry), 2):
                k = entry[i]; v = entry[i+1]
                if isinstance(k, bytes): k = k.decode()
                if isinstance(v, bytes): v = v.decode()
                d[k] = v
            out["masters"].append(d)
        if out["masters"]:
            first = out["masters"][0]
            out["quorum"]                  = first.get("quorum")
            out["failover_timeout"]        = first.get("failover-timeout")
            out["down_after_milliseconds"] = first.get("down-after-milliseconds")
            out["sentinel_count"]          = int(first.get("num-sentinels") or 0)
            out["leader_election_state"]   = first.get("leader-epoch")
            try: out["last_heartbeat_ms"]  = int(first.get("last-hello-time") or 0)
            except: pass
            out["master_health"]           = (first.get("status") == "ok")
            mname = first.get("name")
            if mname:
                reps = sentinel.execute_command("SENTINEL", "REPLICAS", mname) \
                    or sentinel.execute_command("SENTINEL", "SLAVES", mname) or []
                for entry in reps:
                    d = {}
                    for i in range(0, len(entry), 2):
                        k = entry[i]; v = entry[i+1]
                        if isinstance(k, bytes): k = k.decode()
                        if isinstance(v, bytes): v = v.decode()
                        d[k] = v
                    out["replicas"].append(d)
                    out["replica_health"].append({
                        "name":   d.get("name"),
                        "ip":     d.get("ip"),
                        "port":   d.get("port"),
                        "status": d.get("status"),
                        "lag":    d.get("master-link-down-time"),
                    })
    except Exception as e:
        out["ok"] = False
        out["error"] = f"{type(e).__name__}: {e}"
    return out


# History helpers (used by JS for line charts)
_HISTORY: dict[str, list[tuple[float, float]]] = {}
_HISTORY_MAX = 60


def push_history(key: str, value: float) -> list[dict]:
    import time as _t
    arr = _HISTORY.setdefault(key, [])
    arr.append((_t.time(), float(value)))
    if len(arr) > _HISTORY_MAX:
        del arr[: len(arr) - _HISTORY_MAX]
    return [{"t": t, "v": v} for t, v in arr]


def get_history(key: str) -> list[dict]:
    return [{"t": t, "v": v} for t, v in _HISTORY.get(key, [])]
