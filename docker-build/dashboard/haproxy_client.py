"""HAProxy / Keepalived / Patroni cluster observability helpers.

All commands run over SSH (paramiko) on the two haproxy nodes defined
in `dashboard.hosts.HAPROXY_NODES`.  Nothing here touches the database
directly; we only ask HAProxy for its own stats CSV and the kernel for
the floating VIP.

Layout (deployed in prior session, see checkpoint 009):
  - haproxy1 (192.168.50.140)  -- keepalived MASTER
  - haproxy2 (192.168.50.141)  -- keepalived BACKUP
  - VIP      192.168.50.150    -- floats between the two
  - 5000/tcp                    -- writes (Patroni leader only)
  - 5001/tcp                    -- reads (any replica)
  - 5002/tcp                    -- reads on leader
  - 7000/tcp                    -- haproxy stats page (admin:admin)
"""
from __future__ import annotations

import asyncio
import csv
import io
import re
import shlex
import time
import urllib.request
import urllib.error
import base64
from typing import Optional

from dashboard import hosts as hosts_mod
from dashboard.ssh_client import ssh_run


# ----------------------------------------------------------------------
# Configuration
# ----------------------------------------------------------------------

VIP                = hosts_mod.HAPROXY_VIP
STATS_URL          = f"http://{VIP}:7000/stats;csv"
STATS_AUTH         = ("admin", "admin")
WRITE_PORT         = 5000
READ_PORT          = 5001
READ_ON_LEADER_PORT = 5002
STATS_PORT         = 7000

# Map CSV pxname -> friendly port label.  HAProxy emits one pxname per
# (frontend|backend) listen block; with the config we deploy, the same
# pxname appears for both the FRONTEND row and the BACKEND row, and
# `pg_write` / `pg_read` / `pg_read_primary` are the frontend names while
# `pg_primary` / `pg_replicas` / `pg_read_primary` are the backend names.
_BACKEND_PORTS = {
    # frontend pxnames
    "pg_write":         WRITE_PORT,
    "pg_read":          READ_PORT,
    "pg_read_primary":  READ_ON_LEADER_PORT,
    "stats":            STATS_PORT,
    # backend pxnames (same ports, same idea)
    "pg_primary":       WRITE_PORT,
    "pg_replicas":      READ_PORT,
}


# ----------------------------------------------------------------------
# SSH helpers (haproxy nodes use a different key from pgnodes)
# ----------------------------------------------------------------------

def _haproxy_node(token: str) -> dict:
    """Resolve a haproxy1/haproxy2/IP token to a node dict with its own
    Vagrant private key (different from the pgnode key)."""
    token = (token or "").strip().lower()
    for n in hosts_mod.HAPROXY_NODES:
        if token in (n["name"].lower(), n["alias"].lower(), n["host"].lower()):
            return hosts_mod.with_defaults(n)
    raise ValueError(f"unknown haproxy node: {token}")


async def _h_ssh(node_token: str, cmd: str, timeout: int = 10) -> dict:
    n = _haproxy_node(node_token)
    return await ssh_run(n["host"], cmd, n["user"], n["port"], n["key"], timeout=timeout)


async def _ssh_all(cmd: str, timeout: int = 10) -> list[dict]:
    """Run the same command on both haproxy nodes in parallel."""
    return await asyncio.gather(
        *(_h_ssh(n["name"], cmd, timeout=timeout) for n in hosts_mod.HAPROXY_NODES)
    )


# ----------------------------------------------------------------------
# Stats CSV via VIP (HAProxy own stats page, no auth proxy needed)
# ----------------------------------------------------------------------

def _fetch_stats_csv() -> dict:
    """Fetch the HAProxy stats CSV via the VIP. Returns dict with rows + meta."""
    req = urllib.request.Request(STATS_URL, headers={
        "Authorization": "Basic " + base64.b64encode(
            f"{STATS_AUTH[0]}:{STATS_AUTH[1]}".encode()).decode(),
    })
    try:
        with urllib.request.urlopen(req, timeout=4) as r:
            body = r.read().decode()
    except urllib.error.URLError as e:
        return {"error": f"{type(e).__name__}: {e}", "rows": []}
    except Exception as e:
        return {"error": f"{type(e).__name__}: {e}", "rows": []}

    # CSV has a leading "# " on the first line that csv.DictReader doesn't
    # love; strip it.
    body = re.sub(r"^#\s*", "", body, count=1, flags=re.M)
    reader = csv.DictReader(io.StringIO(body))
    rows = [r for r in reader]
    return {"error": None, "rows": rows}


# ----------------------------------------------------------------------
# Public API used by dashboard.app
# ----------------------------------------------------------------------

async def cluster_overview_async() -> dict:
    """One-shot snapshot of VIP / ports / stats / per-node role.

    Runs the SSH probes + stats CSV fetch in parallel.
    """
    # 1) VIP ownership (try from any haproxy node that sees it)
    vip_owner_cmd = (
        f"ip -4 addr show enp0s9 2>/dev/null | "
        f"grep -E 'inet {re.escape(VIP)}/' >/dev/null && echo ME || echo OTHER; "
        f"echo '---KEEP---'; "
        f"systemctl is-active keepalived 2>/dev/null; "
        f"echo '---HAPROXY---'; "
        f"systemctl is-active haproxy 2>/dev/null; "
        f"echo '---STATE---'; "
        f"if [ -f /etc/keepalived/keepalived.conf ]; then "
        f"  grep -E '^\\s*(state|priority|virtual_router_id)' /etc/keepalived/keepalived.conf | tr -d ' '; "
        f"fi"
    )
    # 2) tcp port reachability (write/read/read-primary)
    port_probe = (
        f"for p in {WRITE_PORT} {READ_PORT} {READ_ON_LEADER_PORT} {STATS_PORT}; do "
        f"  timeout 2 bash -c \"</dev/tcp/127.0.0.1/$p\" 2>/dev/null && "
        f"  echo \"$p UP\" || echo \"$p DOWN\"; "
        f"done"
    )
    # 3) haproxy log tail
    log_cmd = "tail -n 25 /var/log/haproxy.log 2>/dev/null || echo 'no log file'"

    owner_task = asyncio.gather(
        _ssh_all(vip_owner_cmd, timeout=8),
        _ssh_all(port_probe,   timeout=15),
        _ssh_all(log_cmd,      timeout=8),
    )
    fetch_task = asyncio.to_thread(_fetch_stats_csv)

    (owner_res, port_res, log_res), stats = await owner_task, await fetch_task

    # Determine VIP owner: a node where 'ME' was echoed for the VIP.
    vip_on = []
    for n, r in zip(hosts_mod.HAPROXY_NODES, owner_res):
        first = (r["stdout"].splitlines() or [""])[0].strip()
        vip_on.append({"node": n["name"], "host": n["host"],
                       "is_vip_owner": first == "ME",
                       "keepalived": None, "haproxy": None, "raw": r["stdout"]})
        # Parse out systemctl states from the body
        for line in r["stdout"].splitlines():
            line = line.strip()
            if line == "active" and "keepalived" not in (vip_on[-1].get("keepalived") or ""):
                if vip_on[-1]["keepalived"] is None:
                    vip_on[-1]["keepalived"] = "active"
            elif line == "inactive":
                if vip_on[-1]["keepalived"] is None:
                    vip_on[-1]["keepalived"] = "inactive"
        # Brute force match
        body = r["stdout"]
        ka = re.search(r"^active$", body, re.M)
        ki = re.search(r"^inactive$", body, re.M)
        vip_on[-1]["keepalived"] = "active" if ka else ("inactive" if ki else "unknown")
        vip_on[-1]["haproxy"]   = "active" if re.search(r"^active$", body, re.M) else "unknown"

    ports = []
    for n, r in zip(hosts_mod.HAPROXY_NODES, port_res):
        for line in r["stdout"].splitlines():
            line = line.strip()
            m = re.match(r"^(\d+)\s+(UP|DOWN)$", line)
            if m:
                ports.append({"node": n["name"], "port": int(m.group(1)),
                              "state": m.group(2)})

    logs = []
    for n, r in zip(hosts_mod.HAPROXY_NODES, log_res):
        logs.append({"node": n["name"], "lines": r["stdout"].splitlines()[-25:]})

    return {
        "vip": VIP,
        "vip_owners": vip_on,
        "ports": ports,
        "stats": stats,
        "logs": logs,
        "ts": time.time(),
    }


def cluster_overview() -> dict:
    return asyncio.run(cluster_overview_async())


# ----------------------------------------------------------------------
# Pretty parsing of the HAProxy stats CSV
# ----------------------------------------------------------------------

def _row_int(row: dict, *keys: str) -> Optional[int]:
    for k in keys:
        v = row.get(k)
        if v is None or v == "":
            continue
        try:
            return int(v)
        except ValueError:
            continue
    return None


def parse_backends(stats_rows: list[dict]) -> list[dict]:
    """Return a list of backends, each with per-server state + counters."""
    by_px: dict[str, list[dict]] = {}
    for r in stats_rows:
        by_px.setdefault(r.get("pxname", ""), []).append(r)

    out = []
    for pxname, rows in by_px.items():
        # Skip the empty / non-backend pseudo entries.
        if not pxname or pxname.startswith("#"):
            continue
        front = next((r for r in rows if r.get("svname") == "FRONTEND"), None)
        back  = next((r for r in rows if r.get("svname") == "BACKEND"),  None)
        servers = [r for r in rows if r.get("svname") not in ("FRONTEND", "BACKEND", "")]

        def _b_int(*keys):
            return _row_int(back or {}, *keys) if back else None

        out.append({
            "name":      pxname,
            "port":      _BACKEND_PORTS.get(pxname),
            "front_status": (front or {}).get("status") or "—",
            "front_scur":   _row_int(front or {}, "scur"),
            "front_smax":   _row_int(front or {}, "smax"),
            "front_rate":   _row_int(front or {}, "rate"),
            "front_stot":   _row_int(front or {}, "stot"),
            "front_bin":    _row_int(front or {}, "bin"),
            "front_bout":   _row_int(front or {}, "bout"),
            "back_status":  (back or {}).get("status") or "—",
            "back_scur":    _b_int("scur"),
            "back_smax":    _b_int("smax"),
            "back_stot":    _b_int("stot"),
            "back_rate":    _b_int("rate"),
            "back_lbtot":   _b_int("lbtot"),
            "servers": [
                {
                    "name":     s.get("svname"),
                    "addr":     s.get("addr"),
                    "status":   s.get("status"),
                    "check":    s.get("check_status"),
                    "weight":   _row_int(s, "weight"),
                    "scur":     _row_int(s, "scur"),
                    "smax":     _row_int(s, "smax"),
                    "stot":     _row_int(s, "stot"),
                    "bin":      _row_int(s, "bin"),
                    "bout":     _row_int(s, "bout"),
                    "downtime": _row_int(s, "downtime"),
                    "lastchg":  _row_int(s, "lastchg"),
                }
                for s in servers
            ],
        })
    # Order: write, read, read_primary, stats, others.
    pref = ["pg_write", "pg_read", "pg_read_primary", "stats",
            "pg_primary", "pg_replicas"]
    out.sort(key=lambda b: (pref.index(b["name"]) if b["name"] in pref else 999, b["name"]))
    return out


# ----------------------------------------------------------------------
# Manual actions
# ----------------------------------------------------------------------

async def failover_async(target: str = "pgnode2",
                         ssh_node: str = "pgnode1") -> dict:
    """Trigger a Patroni manual failover on the leader.

    Runs `patronictl failover` on ssh_node (a pgnode by default — haproxy
    nodes don't have the postgres user) to promote `target` to leader.
    Returns stdout/stderr.
    """
    safe_target = re.sub(r"[^A-Za-z0-9_.-]", "", target)
    cmd = (
        f"sudo -n -u postgres PATH=/usr/local/bin:/usr/bin:/bin "
        f"/usr/local/bin/patronictl -c /etc/patroni.yml failover "
        f"--candidate {safe_target} --force 2>&1"
    )
    # ssh_node must resolve to a pgnode; pgnode* nodes have the postgres
    # user, haproxy* nodes do not.
    n = hosts_mod.find_host(ssh_node)
    if not n:
        return {"host": ssh_node, "command": cmd,
                "stdout": "", "stderr": f"unknown node: {ssh_node}",
                "exit_code": 2}
    return await ssh_run(n["host"], cmd, n["user"], n["port"], n["key"],
                         timeout=30)


def failover(target: str = "pgnode2", ssh_node: str = "pgnode1") -> dict:
    return asyncio.run(failover_async(target, ssh_node))


async def restart_haproxy_async(node_token: str) -> dict:
    n = hosts_mod.find_host(node_token)
    if not n:
        return {"host": node_token, "command": f"restart haproxy on {node_token}",
                "stdout": "", "stderr": f"unknown node: {node_token}",
                "exit_code": 2}
    return await ssh_run(n["host"], "sudo -n systemctl restart haproxy",
                         n["user"], n["port"], n["key"], timeout=20)


def restart_haproxy(node_token: str) -> dict:
    return asyncio.run(restart_haproxy_async(node_token))
