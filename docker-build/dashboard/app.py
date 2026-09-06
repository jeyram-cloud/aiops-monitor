"""Vagrant VM monitoring dashboard — FastAPI backend.

Endpoints (all return JSON; use `?host=pgnode1` or `?host=192.168.32.130`
to target a specific VM, default = first host in inventory):
  GET  /                  — dashboard HTML
  GET  /metrics/cpu       — top -bn1 head + load average
  GET  /metrics/memory    — free -m parsed
  GET  /metrics/disk      — df -h parsed
  GET  /metrics/io        — /proc/diskstats + (iostat if installed)
  GET  /logs/postgres     — last 200 lines of PostgreSQL log
  GET  /logs/mysql        — last 200 lines of MySQL log
  GET  /logs/redis        — last 200 lines of Redis log
  POST /os/run            — body {"command": "...", "host": "pgnode1"}
"""
from __future__ import annotations

import os
import re
import shlex
import shutil
from pathlib import Path
from typing import Optional

from contextlib import asynccontextmanager
from fastapi import FastAPI, HTTPException, Query
import asyncio
from fastapi.responses import HTMLResponse, FileResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field

from dashboard import hosts as hosts_mod
from dashboard.ssh_client import ssh_run
from dashboard import redis_client
from dashboard import pg_client
from dashboard import pg_ai
from dashboard import haproxy_client
from dashboard import chatbot_backend as chatbot
from dashboard import pgbadger_reports
from dashboard import pg_collector as pg_collector_mod
from dashboard import pg_log_ai as pg_log_ai_mod
from dashboard import backup as backup_mod


STATIC_DIR = os.path.join(os.path.dirname(__file__), "static")


# ---- Common log paths (AlmaLinux / RHEL family) ----
PG_LOG_GLOBS = [
    "/var/lib/pgsql/data/log/postgresql-*.log",
    "/var/log/postgresql/postgresql-*.log",
    "/var/log/pgsql/*.log",
    "/var/lib/pgsql/*/data/log/postgresql-*.log",
    # Patroni-managed clusters (PG16 PGDATA = /var/lib/pgsql/16/data)
    "/var/lib/pgsql/16/data/log/postgresql-*.log",
    "/var/lib/pgsql/15/data/log/postgresql-*.log",
    "/var/lib/pgsql/14/data/log/postgresql-*.log",
]
MYSQL_LOG_PATHS = [
    "/var/log/mysqld.log",
    "/var/log/mysql.log",
    "/var/log/mysql/error.log",
    "/var/log/mariadb/mariadb.log",
]
REDIS_LOG_PATHS = [
    "/var/log/redis/redis_6379.log",
    "/var/log/redis/redis_6380.log",
    "/var/log/redis/redis_6381.log",
    "/var/log/redis/redis_6382.log",
    "/var/log/redis/redis_6383.log",
    "/var/log/redis/redis_6384.log",
    "/var/log/redis/redis.log",
    "/var/log/redis/redis-server.log",
    "/var/log/redis.log",
]


def _resolve_host(host_token: Optional[str]) -> dict:
    if not host_token:
        return hosts_mod.list_hosts()[0]
    h = hosts_mod.find_host(host_token)
    if not h:
        raise HTTPException(404, f"unknown host: {host_token}")
    return h


def _first_existing(host: dict, candidates: list[str]) -> Optional[str]:
    """Return the first existing path under the candidates (joined with a `cat $c` shlex)."""
    # Use `ls -1` over the candidates; pick the first existing.
    quoted = " ".join(shlex.quote(c) for c in candidates)
    cmd = f"for f in {quoted}; do [ -r \"$f\" ] && echo \"$f\" && break; done"
    res = ssh_run_sync_quick(host, cmd)
    out = res["stdout"].strip()
    return out or None


def ssh_run_sync_quick(host: dict, command: str) -> dict:
    """Synchronous wrapper for internal helpers (kept sync for simplicity)."""
    import asyncio
    return asyncio.run(ssh_run(host["host"], command, host["user"], host["port"], host["key"]))


# ---- FastAPI app ----
async def _ai_warmup_task() -> None:
    """Pre-load the AI model into Ollama VRAM on boot so the first user
    request doesn't pay the 60-300s cold-load cost.  Failures are silent —
    this is a best-effort optimization."""
    import httpx
    try:
        model = os.environ.get("PG_AI_MODEL", "qwen2.5-coder:14b")
        async with httpx.AsyncClient(timeout=600.0) as c:
            await c.post(
                f"{chatbot.OLLAMA_BASE_URL}/api/chat",
                json={
                    "model": model,
                    "stream": False,
                    "options": {"num_predict": 4, "temperature": 0.0},
                    "messages": [{"role": "user", "content": "hi"}],
                },
            )
    except Exception:
        pass

@asynccontextmanager
async def _lifespan(_app: FastAPI):
    # Schedule the warmup to run after the event loop is fully up.
    asyncio.create_task(_ai_warmup_task())
    yield

app = FastAPI(title="Vagrant VM Monitor", version="1.0.0",
              lifespan=_lifespan)
app.mount("/static", StaticFiles(directory=STATIC_DIR), name="static")


# Wrap the static mount so we never serve a stale copy of index.html,
# postgres.js, or any other asset after the user restarts the dashboard
# or edits files.  Cache-busting headers + version query string (?v=N)
# keeps every reload fresh.
@app.middleware("http")
async def _no_cache_static(request, call_next):
    response = await call_next(request)
    if request.url.path.startswith("/static/") or request.url.path.endswith(
        (".html", ".js", ".css")
    ):
        response.headers["Cache-Control"] = "no-store, no-cache, must-revalidate"
        response.headers["Pragma"] = "no-cache"
        response.headers["Expires"] = "0"
    return response


class RunRequest(BaseModel):
    command: str
    host: Optional[str] = None
    cwd: Optional[str] = None   # optional working directory on the remote host


@app.get("/", response_class=HTMLResponse)
async def root() -> str:
    with open(os.path.join(STATIC_DIR, "index.html")) as f:
        return f.read()


# ---- Per-page HTML routes (so the new tabs are bookmarkable) ----
_HTML_ROUTES = {
    "/postgres.html":         "postgres.html",
    "/postgres-install.html": "postgres-install.html",
    "/pg-installer.html":     "pg-installer.html",
    "/pg-reports.html":       "pg-reports.html",
    "/redis.html":            "redis.html",
    "/pgbadger.html":         "pgbadger.html",
    "/top-activities.html":   "top-activities.html",
    "/exec-analyzer.html":    "exec-analyzer.html",
    "/backup.html":           "backup.html",
    "/backup-reports.html":   "backup-reports.html",
    "/pg-collector.html":     "pg-collector.html",
    "/failover.html":         "failover.html",
    "/patroni-setup.html":    "patroni-setup.html",
    "/hub.html":              "hub.html",
}


for _route, _file in _HTML_ROUTES.items():
    async def _serve(_file=_file):
        with open(os.path.join(STATIC_DIR, _file)) as f:
            return f.read()
    _serve.__name__ = f"serve_{_file.replace('.html','').replace('-','_')}"
    app.add_api_route(_route, _serve, methods=["GET"], response_class=HTMLResponse)


@app.get("/api/hosts")
async def api_hosts() -> list:
    return [
        {"name": h["name"], "alias": h["alias"], "host": h["host"]}
        for h in hosts_mod.list_hosts()
    ]


# ---- Linux-machine host info (read from /etc/hosts + network interfaces) ----
#
# The hub page uses this to build the Oracle / pgAdmin links so they always
# target the Linux host that Docker was installed on, no matter what URL the
# browser used to reach the dashboard (LAN IP, Vagrant private IP, public
# DNS, etc.).
#
# Strategy:
#   1. Try /etc/hosts (mounted from the host by docker-compose / docker run).
#      Pick the first non-loopback, non-comment IPv4 entry.
#   2. Fall back to enumerating the container's network interfaces and pick
#      the first non-loopback IPv4 address.
#   3. Fall back to the Hostname / Host-IP from socket resolution.
@app.get("/api/host-info")
async def api_host_info() -> dict:
    import socket
    import ipaddress

    candidates: list[tuple[str, str, str]] = []  # (source, ip, hostname)

    # --- 1. /etc/hosts (preferred: this is the Linux-machine file) ---------
    etc_hosts_paths = [
        "/etc/hosts",
        "/opt/aiops-monitor/etc/hosts",   # baked-in copy at image build time
    ]
    for path in etc_hosts_paths:
        try:
            with open(path) as fh:
                for raw in fh:
                    line = raw.strip()
                    if not line or line.startswith("#"):
                        continue
                    parts = line.split()
                    if len(parts) < 2:
                        continue
                    ip_str = parts[0]
                    try:
                        ip_obj = ipaddress.ip_address(ip_str)
                    except ValueError:
                        continue
                    if ip_obj.version != 4 or ip_obj.is_loopback:
                        continue
                    hostnames = parts[1:]
                    hostname = hostnames[0] if hostnames else ""
                    candidates.append((f"etc-hosts:{path}", ip_str, hostname))
                    if hostname and hostname != "localhost":
                        break  # first usable non-loopback entry with a real name
        except OSError:
            continue

    # --- 2. Enumerate container's network interfaces -----------------------
    try:
        import netifaces  # type: ignore
        for iface in netifaces.interfaces():
            addrs = netifaces.ifaddresses(iface).get(netifaces.AF_INET, [])
            for a in addrs:
                ip_str = a.get("addr", "")
                try:
                    if ipaddress.ip_address(ip_str).is_loopback:
                        continue
                except ValueError:
                    continue
                candidates.append((f"netifaces:{iface}", ip_str, ""))
    except Exception:
        # netifaces may not be installed; fall back to hostname/IP resolution
        pass

    # --- 3. Last-resort: socket trick -------------------------------------
    try:
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        s.connect(("8.8.8.8", 80))
        ip_str = s.getsockname()[0]
        s.close()
        try:
            if not ipaddress.ip_address(ip_str).is_loopback:
                candidates.append(("socket:UDP", ip_str, ""))
        except ValueError:
            pass
    except Exception:
        pass

    # Pick the best candidate: first one with a hostname beats all the others.
    candidates.sort(key=lambda c: (0 if c[2] else 1))
    chosen_ip, chosen_host = "", ""
    chosen_source = ""
    if candidates:
        chosen_source, chosen_ip, chosen_host = candidates[0]
    if not chosen_host:
        try:
            chosen_host = socket.gethostname()
        except Exception:
            chosen_host = ""

    return {
        "ip":       chosen_ip,
        "hostname": chosen_host,
        "source":   chosen_source,
        "candidates": [
            {"ip": ip, "hostname": host, "source": src}
            for src, ip, host in candidates[:8]
        ],
        # Browser-side info for diagnostics
        "browser_host": None,   # filled in by the client when it fetches
    }


# ---- Metrics ----
@app.get("/metrics/cpu")
async def metrics_cpu(host: Optional[str] = Query(default=None)) -> dict:
    h = _resolve_host(host)
    cmd = "top -bn1 | head -10; echo '---LOAD---'; uptime; echo '---CORES---'; nproc"
    res = await ssh_run(h["host"], cmd, h["user"], h["port"], h["key"])
    return _parse_cpu(res)


def _parse_cpu(res: dict) -> dict:
    out = res["stdout"]
    # Parse load average
    load_avg = {"1m": None, "5m": None, "15m": None}
    m = re.search(r"load average[s]?:\s*([\d.]+),\s*([\d.]+),\s*([\d.]+)", out)
    if m:
        load_avg = {"1m": float(m.group(1)), "5m": float(m.group(2)), "15m": float(m.group(3))}
    # Parse CPU line — %Cpu(s):  0.0 us,  0.0 sy,  0.0 ni,100.0 id,  0.0 wa,  0.0 hi,  0.0 si,  0.0 st
    cpu = {"us": None, "sy": None, "ni": None, "id": None, "wa": None, "hi": None, "si": None, "st": None}
    cpu_used_percent = None
    for line in out.splitlines():
        if "%Cpu(s)" in line or "Cpu(s):" in line:
            m = re.search(r"([\d.]+)\s*us,?\s*([\d.]+)\s*sy,?\s*([\d.]+)\s*ni,?\s*([\d.]+)\s*id,?\s*([\d.]+)\s*wa,?\s*([\d.]+)\s*hi,?\s*([\d.]+)\s*si,?\s*([\d.]+)\s*st", line)
            if m:
                cpu = {k: float(v) for k, v in zip(cpu.keys(), m.groups())}
                idle = cpu.get("id") or 0.0
                cpu_used_percent = round(100.0 - idle, 1)
            break
    # Parse cores
    cores = None
    m = re.search(r"^(\d+)\s*$", out, re.M)
    if m:
        cores = int(m.group(1))
    # Uptime
    uptime_str = None
    m = re.search(r"top - \S+ up ([^,]+),", out)
    if m:
        uptime_str = m.group(1).strip()
    return {
        "host": res["host"],
        "load_average": load_avg,
        "cores": cores,
        "uptime": uptime_str,
        "cpu": cpu,
        "cpu_used_percent": cpu_used_percent,
        "exit_code": res["exit_code"],
    }


@app.get("/metrics/memory")
async def metrics_memory(host: Optional[str] = Query(default=None)) -> dict:
    h = _resolve_host(host)
    cmd = "free -m; echo '---SWAP---'; swapon --show 2>/dev/null || cat /proc/swaps | head -5"
    res = await ssh_run(h["host"], cmd, h["user"], h["port"], h["key"])
    return _parse_memory(res)


def _parse_memory(res: dict) -> dict:
    out = res["stdout"]
    mem = {"total_mb": None, "used_mb": None, "free_mb": None, "shared_mb": None,
           "buff_cache_mb": None, "available_mb": None, "used_percent": None}
    swap = {"total_mb": None, "used_mb": None, "free_mb": None, "used_percent": None}
    for line in out.splitlines():
        parts = line.split()
        if not parts:
            continue
        if parts[0] == "Mem:":
            # Mem: total used free shared buff/cache available
            try:
                mem["total_mb"]    = int(parts[1])
                mem["used_mb"]     = int(parts[2])
                mem["free_mb"]     = int(parts[3])
                if len(parts) >= 5: mem["shared_mb"]    = int(parts[4])
                if len(parts) >= 6: mem["buff_cache_mb"] = int(parts[5])
                if len(parts) >= 7: mem["available_mb"] = int(parts[6])
                if mem["total_mb"]:
                    mem["used_percent"] = round(mem["used_mb"] / mem["total_mb"] * 100, 1)
            except (ValueError, IndexError):
                pass
        elif parts[0] == "Swap:":
            try:
                swap["total_mb"] = int(parts[1])
                swap["used_mb"]  = int(parts[2])
                swap["free_mb"]  = int(parts[3])
                if swap["total_mb"]:
                    swap["used_percent"] = round(swap["used_mb"] / swap["total_mb"] * 100, 1)
            except (ValueError, IndexError):
                pass
    return {"host": res["host"], "memory": mem, "swap": swap, "exit_code": res["exit_code"]}


@app.get("/metrics/disk")
async def metrics_disk(host: Optional[str] = Query(default=None)) -> dict:
    h = _resolve_host(host)
    cmd = "df -h; echo '---INODES---'; df -i"
    res = await ssh_run(h["host"], cmd, h["user"], h["port"], h["key"])
    return _parse_disk(res)


def _parse_disk(res: dict) -> dict:
    out = res["stdout"]
    filesystems = []
    in_inode = False
    for line in out.splitlines():
        if "Inodes" in line and "IUsed" in line:
            in_inode = True
            continue
        if in_inode:
            parts = line.split()
            if len(parts) >= 6 and parts[1].startswith("/"):
                filesystems.append({
                    "mount": parts[5], "size": parts[1], "used": parts[2],
                    "avail": parts[3], "use_percent": _pct(parts[4]),
                    "inodes_use_percent": _pct(parts[4]),
                })
            continue
        parts = line.split()
        if not parts or parts[0] == "Filesystem":
            continue
        if len(parts) >= 6 and (parts[0].startswith("/") or parts[5].startswith("/")):
            filesystems.append({
                "filesystem": parts[0],
                "size":  parts[1],
                "used":  parts[2],
                "avail": parts[3],
                "use_percent": _pct(parts[4]),
                "mount": parts[5],
            })
    # also parse inodes list (second `df -i` output) — attach inodes info
    return {"host": res["host"], "filesystems": filesystems, "exit_code": res["exit_code"]}


def _pct(s: str):
    if s is None:
        return None
    s = str(s).strip().rstrip("%")
    try:
        return float(s)
    except ValueError:
        return None


@app.get("/metrics/io")
async def metrics_io(host: Optional[str] = Query(default=None)) -> dict:
    h = _resolve_host(host)
    has_iostat = (await ssh_run(h["host"], "command -v iostat >/dev/null && echo Y || echo N",
                                h["user"], h["port"], h["key"]))["stdout"].strip() == "Y"
    if has_iostat:
        # Two samples: skip the first (since boot), keep the second
        cmd = "iostat -dx 1 2 | sed -n '/^Device/,/^$/{/^Device/d; /^$/d; p}' | tail -n +1"
        res = await ssh_run(h["host"], cmd, h["user"], h["port"], h["key"])
        return _parse_iostat(res, has_iostat)
    # Fallback: /proc/diskstats
    cmd = "cat /proc/diskstats"
    res = await ssh_run(h["host"], cmd, h["user"], h["port"], h["key"])
    return _parse_diskstats(res, has_iostat)


def _parse_iostat(res: dict, has_iostat: bool) -> dict:
    devices = []
    # iostat -dx columns: Device r/s w/s rkB/s wkB/s rrqm/s wrqm/s %rrqm %wrqm r_await w_await aqu-sz rareq-sz wareq-sz svctm %util
    for line in res["stdout"].splitlines():
        parts = line.split()
        if not parts:
            continue
        try:
            d = {
                "device":        parts[0],
                "r_per_s":       float(parts[1]),
                "w_per_s":       float(parts[2]),
                "rkB_per_s":     float(parts[3]),
                "wkB_per_s":     float(parts[4]),
                "rrqm_per_s":    float(parts[5]),
                "wrqm_per_s":    float(parts[6]),
                "rrqm_pct":      float(parts[7]),
                "wrqm_pct":      float(parts[8]),
                "r_await_ms":    float(parts[9]),
                "w_await_ms":    float(parts[10]),
                "aqu_sz":        float(parts[11]),
                "rareq_sz_kB":   float(parts[12]),
                "wareq_sz_kB":   float(parts[13]),
                "await_ms":      None,  # computed below
                "util_pct":      _pct(parts[14]),
            }
            d["await_ms"] = round(d["r_await_ms"] + d["w_await_ms"], 2)
            d["throughput_kB_per_s"] = round(d["rkB_per_s"] + d["wkB_per_s"], 2)
            devices.append(d)
        except (ValueError, IndexError):
            continue
    return {"host": res["host"], "iostat_available": has_iostat,
            "devices": devices, "exit_code": res["exit_code"]}


def _parse_diskstats(res: dict, has_iostat: bool) -> dict:
    devices = []
    # /proc/diskstats columns:
    # major minor name reads_completed reads_merged sectors_read time_reading writes_completed ...
    for line in res["stdout"].splitlines():
        parts = line.split()
        if len(parts) < 14:
            continue
        name = parts[2]
        # Skip partitions and ram/loop
        if any(name.startswith(p) for p in ("loop", "ram", "dm-", "md", "sr", "fd")):
            continue
        try:
            d = {
                "device":        name,
                "reads_completed":   int(parts[3]),
                "reads_merged":      int(parts[4]),
                "sectors_read":      int(parts[5]),
                "read_time_ms":      int(parts[6]),
                "writes_completed":  int(parts[7]),
                "writes_merged":     int(parts[8]),
                "sectors_written":   int(parts[9]),
                "write_time_ms":     int(parts[10]),
            }
            # Convert sectors (512B) -> kB
            d["read_kB"]  = d["sectors_read"] * 512 // 1024
            d["write_kB"] = d["sectors_written"] * 512 // 1024
            devices.append(d)
        except ValueError:
            continue
    return {"host": res["host"], "iostat_available": has_iostat,
            "devices": devices, "exit_code": res["exit_code"]}


# ---- Logs ----
async def _tail_log(host: dict, candidates: list[str], lines: int = 200) -> dict:
    quoted = " ".join(shlex.quote(c) for c in candidates)
    # Find the first existing log file among candidates, then tail it.
    # Vagrant-managed nodes often have the log file owned by postgres:postgres
    # in a mode 700 directory.  The vagrant user has passwordless sudo, so we
    # try a sudo-read fallback for any candidate that the vagrant user can't
    # read directly.  We have to wrap the whole thing in `sudo -n bash -c`
    # so the shell that expands the glob is running as root, otherwise the
    # vagrant user can't even *stat* the directory entry.
    cmd = (
        f"for f in {quoted}; do "
        f"  if [ -r \"$f\" ]; then echo \"==FILE==$f\"; tail -n {lines} \"$f\"; exit 0; fi; "
        f"done; "
        f"if sudo -n /bin/bash -c 'for f in {quoted}; do "
        f"    if [ -r \"$f\" ]; then echo \"==FILE==$f\"; tail -n {lines} \"$f\"; exit 0; fi; "
        f"  done; exit 1'; then exit 0; fi; "
        f"echo 'No matching log file found among:'; printf '  %s\\n' {quoted}"
    )
    res = await ssh_run(host["host"], cmd, host["user"], host["port"], host["key"])
    file_marker = None
    body = res["stdout"]
    for line in body.splitlines():
        if line.startswith("==FILE=="):
            file_marker = line.replace("==FILE==", "").strip()
            body = body.split(line, 1)[1]
            break
    return {
        "host": host["host"],
        "log_file": file_marker,
        "lines_requested": lines,
        "content": body,
        "exit_code": res["exit_code"],
    }


@app.get("/logs/postgres")
async def logs_postgres(host: Optional[str] = Query(default=None), lines: int = 200) -> dict:
    return await _tail_log(_resolve_host(host), PG_LOG_GLOBS, lines)


@app.get("/logs/mysql")
async def logs_mysql(host: Optional[str] = Query(default=None), lines: int = 200) -> dict:
    return await _tail_log(_resolve_host(host), MYSQL_LOG_PATHS, lines)


@app.get("/logs/redis")
async def logs_redis(host: Optional[str] = Query(default=None), lines: int = 200) -> dict:
    return await _tail_log(_resolve_host(host), REDIS_LOG_PATHS, lines)


# ---- OS command runner ----
@app.post("/os/run")
async def os_run(req: RunRequest) -> dict:
    h = _resolve_host(req.host)

    # Each `exec_command` runs in a fresh shell with cwd=$HOME, so chained
    # `cd dir && ls` only works if the second command is part of the same
    # shell invocation. We wrap the user's command in a single `bash -lc`
    # invocation (or fall back to `sh -c`) so all parts share state.
    # The optional `cwd` field sets the working directory for the whole call.
    if req.cwd:
        cd_prefix = f"cd {shlex.quote(req.cwd)} && "
    else:
        cd_prefix = ""

    # Use bash if available (login shell, so PATH is right), else sh
    runner = (
        f"bash -lc {shlex.quote(cd_prefix + req.command)}"
        if shutil.which("bash") is not None
        else f"sh -c {shlex.quote(cd_prefix + req.command)}"
    )

    res = await ssh_run(h["host"], runner, h["user"], h["port"], h["key"], timeout=120)
    return {
        "host": res["host"],
        "command": req.command,
        "cwd": req.cwd,
        "stdout": res["stdout"],
        "stderr": res["stderr"],
        "exit_code": res["exit_code"],
    }


# ---- Redis Cluster monitor ----
@app.get("/api/redis/cluster")
async def api_redis_cluster() -> dict:
    """Top-level CLUSTER INFO from the first master plus the parsed topology.

    Returns a flat, dashboard-friendly payload: the live cluster_* fields are
    hoisted to the top level (so the JS can read `data.cluster_state`
    directly), and we add a few derived counts.
    """
    ci = redis_client.cluster_info()
    info = ci.get("info") or {}
    nodes = redis_client.cluster_nodes()
    masters = [n for n in nodes if n.get("role") == "master"]
    slaves  = [n for n in nodes if n.get("role") == "slave"]
    slots_assigned = int(info.get("cluster_slots_assigned") or 0)
    out = {
        # Status
        "ok":               ci.get("ok", False),
        "error":            ci.get("error"),
        "queried_host":     ci.get("host"),
        "queried_port":     ci.get("port"),
        # Hoisted cluster fields (raw values, as strings like CLUSTER INFO)
        "cluster_state":            info.get("cluster_state"),
        "cluster_slots_assigned":   slots_assigned,
        "cluster_slots_ok":         int(info.get("cluster_slots_ok") or 0),
        "cluster_slots_pfail":      int(info.get("cluster_slots_pfail") or 0),
        "cluster_slots_fail":       int(info.get("cluster_slots_fail") or 0),
        "cluster_known_nodes":      int(info.get("cluster_known_nodes") or 0),
        "cluster_size":             int(info.get("cluster_size") or 0),
        "cluster_current_epoch":    int(info.get("cluster_current_epoch") or 0),
        "cluster_stats_messages_received": int(info.get("cluster_stats_messages_received") or 0),
        # Derived
        "nodes_total":      len(nodes),
        "masters_count":    len(masters),
        "slaves_count":     len(slaves),
        "slots_total":      16384,
        # Full detail (so the table can render without a second call)
        "nodes":            nodes,
        "topology":         redis_client.all_nodes(),
    }
    return out


@app.get("/api/redis/nodes")
async def api_redis_nodes() -> dict:
    """Per-node live stats (DBSIZE, INFO, memory, ops, hit rate)."""
    nodes = redis_client.per_node_stats()
    return {
        "nodes": nodes,
        "totals": {
            "dbsize":     sum((n.get("dbsize") or 0) for n in nodes),
            "memory_mb":  round(sum((n.get("used_memory_bytes") or 0) for n in nodes) / 1024 / 1024, 2),
            "ops":        sum((n.get("instantaneous_ops_per_sec") or 0) for n in nodes),
            "clients":    sum((n.get("connected_clients") or 0) for n in nodes),
        },
    }


@app.get("/api/redis/slots")
async def api_redis_slots() -> dict:
    """Slot distribution across masters (for the pie chart)."""
    nodes = redis_client.cluster_nodes()
    return {"masters": redis_client.slot_distribution(nodes)}


# ----- extended monitoring endpoints -----

@app.get("/api/redis/master-replica")
async def api_redis_master_replica() -> dict:
    """Per-node replication details: role, link status, offset, lag, sync
    state, backlog, connected replicas, network IO, commands/sec, hit/miss,
    evictions, expired keys, memory, CPU."""
    return redis_client.master_replica_info()


@app.get("/api/redis/server")
async def api_redis_server() -> dict:
    """General Redis server monitoring: CPU, memory, maxmemory %,
    fragmentation, persistence (RDB/AOF), last save, fork time, slowlog,
    network bandwidth, clients, blocked clients, latency."""
    return redis_client.server_info()


@app.get("/api/redis/cluster-bus")
async def api_redis_cluster_bus() -> dict:
    """Cluster bus stats: cluster state, slot distribution, shard health,
    node availability, failover events, migrating/importing slots, cluster
    messages sent/received, cluster bus ping latency."""
    return redis_client.cluster_bus_info()


@app.get("/api/redis/sentinel")
async def api_redis_sentinel() -> dict:
    """Sentinel monitoring (graceful empty when Sentinel isn't running)."""
    return redis_client.sentinel_info()


@app.post("/api/redis/flushall")
async def api_redis_flushall() -> dict:
    """FLUSHALL across all 3 masters (drops every key in the cluster)."""
    import redis as _redis
    masters = redis_client.master_nodes()
    results = []
    for m in masters:
        try:
            r = _redis.Redis(host=m["host"], port=m["port"], socket_timeout=2.0, decode_responses=True)
            before = r.dbsize()
            r.execute_command("FLUSHALL")
            after = r.dbsize()
            results.append({"name": m["name"], "host": m["host"], "port": m["port"],
                            "before": before, "after": after, "ok": True})
        except Exception as e:
            results.append({"name": m["name"], "host": m["host"], "port": m["port"],
                            "ok": False, "error": f"{type(e).__name__}: {e}"})
    return {"results": results, "ok": all(r["ok"] for r in results)}


@app.get("/redis.html", response_class=HTMLResponse)
async def redis_monitor_page() -> str:
    """The Redis cluster monitor UI."""
    with open(os.path.join(STATIC_DIR, "redis.html")) as f:
        return f.read()


# ----------------------------------------------------------------------
# PostgreSQL manager / monitor endpoints
# ----------------------------------------------------------------------

@app.get("/postgres.html", response_class=HTMLResponse)
async def postgres_page() -> str:
    with open(os.path.join(STATIC_DIR, "postgres.html")) as f:
        return f.read()


@app.get("/postgres-install.html", response_class=HTMLResponse)
async def postgres_install_page() -> str:
    with open(os.path.join(STATIC_DIR, "postgres-install.html")) as f:
        return f.read()


@app.get("/pg-installer.html", response_class=HTMLResponse)
async def pg_installer_page() -> str:
    with open(os.path.join(STATIC_DIR, "pg-installer.html")) as f:
        return f.read()


@app.get("/pg-collector.html", response_class=HTMLResponse)
async def pg_collector_page() -> str:
    with open(os.path.join(STATIC_DIR, "pg-collector.html")) as f:
        return f.read()


@app.get("/api/pg/hosts")
async def api_pg_hosts() -> list:
    return [{"name": h["name"], "host": h["host"]} for h in hosts_mod.list_hosts()]


@app.get("/api/pg/ai/report")
async def api_pg_ai_report(host: Optional[str] = Query(default=None),
                           dbname: str = Query(default="postgres"),
                           schema: str = Query(default="public")) -> dict:
    """Auto-generate a full performance + AI recommendation HTML report
    for the requested pgnode (defaults to the Patroni leader) and save it
    to static/reports/.  Returns the same metadata dict that the chatbot
    tool emits so the frontend can open the file in a new tab.

    `schema` (default "public") scopes big/stale/index/long/blocking
    queries to a single schema — useful for benches and per-app audits.
    Use "all" to leave the schema filter off."""
    try:
        meta = await chatbot.build_perf_report(dbname=dbname, target=host,
                                              schema=schema)
        meta.setdefault("ok", True)
        return meta
    except Exception as e:
        return {"ok": False, "error": f"{type(e).__name__}: {e}"}


@app.get("/api/pg/ai/log")
async def api_pg_ai_log(host: Optional[str] = Query(default=None),
                        lines: int = Query(default=5000),
                        model: Optional[str] = Query(default=None)) -> dict:
    """Fetch the most recent `lines` of the PostgreSQL log on `host`,
    summarise the FATAL / ERROR / WARNING / slow-query mix, and ask
    Ollama for a single crit/warn/ok report with findings + suggestions.

    Mirrors the pg_collector AI Analyze endpoint shape so the frontend
    can reuse the same card renderer."""
    try:
        return await pg_log_ai_mod.analyze_log(host or "pgnode1",
                                                lines=lines, model=model)
    except Exception as e:
        return {"ok": False, "error": f"{type(e).__name__}: {e}",
                "host": host}


# --- install / cluster ops (SSH) ----------------------------------------

@app.get("/api/pg/detect")
async def api_pg_detect(host: Optional[str] = Query(default=None)) -> dict:
    h = _resolve_host(host)
    raw = await pg_client._ssh_async(h,
        "echo '---PKG---'; (rpm -qa 2>/dev/null | grep -iE 'postgres|patroni|haproxy|keepalived|etcd' | sort) || true; "
        "echo '---BIN---'; (command -v psql; command -v patronictl; command -v pg_ctlcluster; command -v pg_lsclusters; command -v haproxy; command -v keepalived; command -v etcd) || true; "
        "echo '---SVC---'; (systemctl list-unit-files 2>/dev/null | grep -iE 'postgres|patroni|haproxy|keepalived|etcd') || true; "
        "echo '---ACT---'; (systemctl is-active postgresql-17 postgresql-16 patroni haproxy keepalived 2>/dev/null) || true; "
        "echo '---RUN---'; (pg_lsclusters 2>/dev/null) || (ps -ef | grep -E 'postgres|patroni|haproxy|keepalived|etcd' | grep -v grep) || true; "
        "echo '---VER---'; (psql --version 2>/dev/null) || (rpm -q postgresql17-server 2>/dev/null) || (rpm -q postgresql16-server 2>/dev/null) || true",
        timeout=30)
    # The JS side expects { psql_version, packages, services, running }.
    # We have to parse the raw stdout ourselves and rebuild the dict.
    out = raw.get("stdout") or ""
    sections: dict[str, list[str]] = {"PKG": [], "BIN": [], "SVC": [],
                                       "ACT": [], "RUN": [], "VER": []}
    cur: Optional[str] = None
    for line in out.splitlines():
        s = line.strip()
        if s.startswith("---") and s.endswith("---"):
            tag = s.strip("-").strip()
            if tag in sections:
                cur = tag
            else:
                cur = None
            continue
        if cur and s:
            sections[cur].append(s)
    return {
        "ok": True,
        "host": h.get("host"),
        "psql_version": (sections["VER"][0] if sections["VER"] else "not found"),
        "packages":   sections["PKG"],
        "binaries":   sections["BIN"],
        "services":   sections["SVC"],
        "active":     sections["ACT"],
        "running":    sections["RUN"],
        "raw":        out,
        "exit_code":  raw.get("exit_code", 0),
    }


# ========================================================================
# Patroni cluster installer (read cluster.conf, list/render scripts, run
# provisioning steps).
# ========================================================================

CLUSTER_CONF_PATH = os.getenv("PGVMS_CLUSTER_CONF", str(Path(__file__).parent / "cluster.conf"))
SCRIPTS_DIR       = os.getenv("PGVMS_SCRIPTS_DIR",   str(Path(__file__).parent))
TEARDOWN_PATH     = os.getenv("PGVMS_TEARDOWN_PATH", str(Path(__file__).parent / "teardown.sh"))
VAGRANT_ROOT      = os.getenv("PGVMS_ROOT",          "/Users/jey/pgvms")
SSH_CONFIG_PATH   = os.path.join(VAGRANT_ROOT, ".vagrant")
VAGRANT_PRIVKEY   = os.path.expanduser(os.getenv("MONITOR_SSH_KEY", "~/.ssh/id_rsa"))

# Self-contained Patroni-Setup dir (a snapshot of pglab's Vagrantfile +
# vagrant-configs/) used by the failover page. Defaults to a sibling
# directory next to this app so the dashboard stays self-contained.
PATRONI_SETUP_DIR = os.getenv("PGVMS_PATRONI_SETUP_DIR",
                              str(Path(__file__).parent / "Patroni-Setup"))


def _parse_bash_list(value: str) -> list[str]:
    """Tokenize a bash array literal like '(a b "c d" e)' into ['a','c d','e']."""
    if not value:
        return []
    inner = value.strip()
    if inner.startswith("(") and inner.endswith(")"):
        inner = inner[1:-1]
    try:
        import shlex as _shlex
        toks = _shlex.split(inner)
    except Exception:
        toks = inner.split()
    return [t for t in toks if t]


def _parse_cluster_conf(path: str) -> dict:
    """Parse cluster.conf into a dict of {section: {key: value, lists: [...]}}.

    Bash 3.2 (macOS) has no associative arrays, so the conf uses pattern
    NODE_IP_<name>=<ip> and NODE_HOST_<name>=<host>. Parse those with regex.
    """
    raw = ""
    try:
        with open(path) as _f:
            raw = _f.read()
    except FileNotFoundError:
        return {
            "error": f"cluster.conf not found at {path}",
            "db_nodes": [], "lb_nodes": [], "etcd_nodes": [],
            "vip_write": "", "vip_read": "",
            "vip_port_write": 0, "vip_port_read": 0,
            "patroni_nodes": [],
            "raw": "",
        }

    ip_re    = re.compile(r'^NODE_IP_(\w+)\s*=\s*"([^"]+)"', re.M)
    host_re  = re.compile(r'^NODE_HOST_(\w+)\s*=\s*"([^"]+)"', re.M)
    db_re    = re.compile(r'^DB_NODES=\(([^)]+)\)', re.M)
    etcd_re  = re.compile(r'^ETCD_NODES=\(([^)]+)\)', re.M)
    lb_re    = re.compile(r'^LB_VMS=\(([^)]+)\)', re.M)
    vipw_re  = re.compile(r'^VIP_WRITE\s*=\s*"([^"]+)"', re.M)
    vipr_re  = re.compile(r'^VIP_READ\s*=\s*"([^"]+)"', re.M)
    vportw_re = re.compile(r'^VIP_PORT_WRITE\s*=\s*(\d+)', re.M)
    vportr_re = re.compile(r'^VIP_PORT_READ\s*=\s*(\d+)', re.M)

    ip_map: dict[str, str]   = {m.group(1): m.group(2) for m in ip_re.finditer(raw)}
    host_map: dict[str, str] = {m.group(1): m.group(2) for m in host_re.finditer(raw)}

    db_list    = _parse_bash_list(db_re.search(raw).group(1))   if db_re.search(raw)   else []
    etcd_list  = _parse_bash_list(etcd_re.search(raw).group(1)) if etcd_re.search(raw) else []
    lb_list    = _parse_bash_list(lb_re.search(raw).group(1))   if lb_re.search(raw)   else []

    vip_write = vipw_re.search(raw).group(1) if vipw_re.search(raw) else ""
    vip_read  = vipr_re.search(raw).group(1) if vipr_re.search(raw) else ""
    try:
        vip_port_write = int(vportw_re.search(raw).group(1)) if vportw_re.search(raw) else 5000
    except Exception:
        vip_port_write = 5000
    try:
        vip_port_read  = int(vportr_re.search(raw).group(1)) if vportr_re.search(raw) else 5001
    except Exception:
        vip_port_read = 5001

    db_nodes = [{"name": n, "ip": ip_map.get(n, "")} for n in db_list]
    lb_nodes = [{
        "name": n,
        "ip":   ip_map.get(n, ""),
        "host": host_map.get(n, n),
    } for n in lb_list]
    patroni_nodes = [f"{ip_map.get(n, '')}:5432" for n in db_list if ip_map.get(n)]

    def _scalar(pat, default=""):
        m = pat.search(raw)
        return m.group(1) if m else default

    vip = {
        "port_write":      vip_port_write,
        "port_read":       vip_port_read,
        "subnet_cidr":     _scalar(re.compile(r'^VIP_SUBNET_CIDR\s*=\s*"([^"]+)"', re.M), "192.168.50.0/24"),
        "cidr_len":        _scalar(re.compile(r'^VIP_CIDR_LEN\s*=\s*"([^"]+)"', re.M), "24"),
        "auth":            _scalar(re.compile(r'^KEEPALIVED_AUTH\s*=\s*"([^"]+)"', re.M), "pgtcluster"),
        "router_id":       _scalar(re.compile(r'^KEEPALIVED_ROUTER_ID\s*=\s*"([^"]+)"', re.M), "51"),
        "priority_master": _scalar(re.compile(r'^KEEPALIVED_PRIORITY_MASTER\s*=\s*"([^"]+)"', re.M), "110"),
        "priority_backup": _scalar(re.compile(r'^KEEPALIVED_PRIORITY_BACKUP\s*=\s*"([^"]+)"', re.M), "100"),
    }

    credentials = {
        "pg_superuser":         _scalar(re.compile(r'^PG_SUPERUSER\s*=\s*"([^"]+)"', re.M), "postgres"),
        "pg_superuser_password": _scalar(re.compile(r'^PG_SUPERUSER_PASSWORD\s*=\s*"([^"]+)"', re.M), "Postgres@123"),
        "pg_repl_user":         _scalar(re.compile(r'^PG_REPL_USER\s*=\s*"([^"]+)"', re.M), "replicator"),
        "pg_repl_password":     _scalar(re.compile(r'^PG_REPL_PASSWORD\s*=\s*"([^"]+)"', re.M), "Replicator@123"),
        "pg_admin_user":        _scalar(re.compile(r'^PG_ADMIN_USER\s*=\s*"([^"]+)"', re.M), "admin"),
        "pg_admin_password":    _scalar(re.compile(r'^PG_ADMIN_PASSWORD\s*=\s*"([^"]+)"', re.M), "Admin@123"),
        "pg_database":          _scalar(re.compile(r'^PG_DATABASE\s*=\s*"([^"]+)"', re.M), "postgres"),
        "pg_listen_port":       _scalar(re.compile(r'^PG_LISTEN_PORT\s*=\s*"([^"]+)"', re.M), "5432"),
        "haproxy_stats_user":     _scalar(re.compile(r'^HAPROXY_STATS_USER\s*=\s*"([^"]+)"', re.M), "admin"),
        "haproxy_stats_password": _scalar(re.compile(r'^HAPROXY_STATS_PASSWORD\s*=\s*"([^"]+)"', re.M), "admin@123"),
        "etcd_cluster_token":   _scalar(re.compile(r'^ETCD_CLUSTER_TOKEN\s*=\s*"([^"]+)"', re.M), "pgvm-etcd-cluster-token"),
        "patroni_scope":        _scalar(re.compile(r'^PATRONI_SCOPE\s*=\s*"([^"]+)"', re.M), "pat-cluster"),
        "patroni_namespace":    _scalar(re.compile(r'^PATRONI_NAMESPACE\s*=\s*"([^"]+)"', re.M), "/service/"),
    }

    db_subnet = {
        "cidr": _scalar(re.compile(r'^DB_SUBNET\s*=\s*"([^"]+)"', re.M), "192.168.32.0/16"),
    }

    return {
        "db_nodes":       db_nodes,
        "etcd_nodes":     etcd_list,
        "lb_nodes":       lb_nodes,
        "vip_write":      vip_write,
        "vip_read":       vip_read,
        "vip_port_write": vip_port_write,
        "vip_port_read":  vip_port_read,
        "patroni_nodes":  patroni_nodes,
        "vip":            vip,
        "credentials":    credentials,
        "db_subnet":      db_subnet,
        "ip_map":         ip_map,
        "host_map":       host_map,
        "raw":            raw,
    }


def _list_scripts() -> list[dict]:
    """Return list of {name, size, path} for every .sh in SCRIPTS_DIR."""
    p = Path(SCRIPTS_DIR)
    if not p.exists():
        return []
    out: list[dict] = []
    for f in sorted(p.glob("*.sh")):
        out.append({"name": f.name, "size": f.stat().st_size, "path": str(f)})
    return out


def _read_script(name: str) -> str:
    """Read a script's contents from SCRIPTS_DIR.  Block path traversal."""
    if not name or "/" in name or ".." in name or not name.endswith(".sh"):
        raise HTTPException(404, "script not found")
    fp = Path(SCRIPTS_DIR) / name
    if not fp.exists():
        raise HTTPException(404, "script not found")
    return fp.read_text()


async def _run_local_cmd(cmd: str, timeout: int = 600, cwd: str | None = None) -> dict:
    """Run a shell command locally via asyncio and return stdout/stderr/exit_code."""
    proc = await asyncio.create_subprocess_shell(
        cmd,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
        cwd=cwd,
    )
    try:
        out, err = await asyncio.wait_for(proc.communicate(), timeout=timeout)
    except asyncio.TimeoutError:
        try:
            proc.kill()
        finally:
            try:
                await proc.wait()
            except Exception:
                pass
        return {"stdout": "", "stderr": f"timeout after {timeout}s", "exit_code": 124, "host": "localhost"}
    return {
        "stdout":    out.decode(errors="replace"),
        "stderr":    err.decode(errors="replace"),
        "exit_code": proc.returncode,
        "host":      "localhost",
    }


_VAGRANT_SSH_CACHE: dict[str, dict] = {}
_VAGRANT_SSH_CACHE_TTL = 30  # seconds


async def _vagrant_ssh_config(vm: str) -> dict:
    """Return {host, port, key_path, user} for a vagrant VM, cached briefly."""
    import time as _t
    now = _t.time()
    cached = _VAGRANT_SSH_CACHE.get(vm)
    if cached and (now - cached.get("ts", 0)) < _VAGRANT_SSH_CACHE_TTL:
        return cached["cfg"]
    cmd = f"cd {shlex.quote(VAGRANT_ROOT)} && vagrant ssh-config {shlex.quote(vm)}"
    res = await _run_local_cmd(cmd, timeout=30)
    cfg = {"host": "127.0.0.1", "port": 22, "user": "vagrant", "key_path": VAGRANT_PRIVKEY}
    if res["exit_code"] == 0:
        for line in res["stdout"].splitlines():
            line = line.strip()
            if line.startswith("HostName "):
                cfg["host"] = line.split()[1]
            elif line.startswith("Port "):
                cfg["port"] = int(line.split()[1])
            elif line.startswith("User "):
                cfg["user"] = line.split()[1]
            elif line.startswith("IdentityFile "):
                cfg["key_path"] = os.path.expanduser(line.split()[1])
    _VAGRANT_SSH_CACHE[vm] = {"cfg": cfg, "ts": now}
    return cfg


async def _ssh_on_vm(vm: str, command: str, timeout: int = 600) -> dict:
    """Run `command` on a vagrant VM using paramiko with the vagrant key/port."""
    cfg = await _vagrant_ssh_config(vm)
    return await ssh_run(
        host=cfg["host"],
        command=command,
        user=cfg["user"],
        port=cfg["port"],
        key_path=cfg["key_path"],
        timeout=timeout,
    )


async def _run_step_cluster_deploy(timeout: int = 900) -> dict:
    """Run cluster-deploy.sh locally (vagrant up + provisioning)."""
    cmd = f"bash {shlex.quote(os.path.join(SCRIPTS_DIR, 'cluster-deploy.sh'))}"
    return await _run_local_cmd(cmd, timeout=timeout, cwd=VAGRANT_ROOT)


async def _run_step_common_setup(timeout: int = 600) -> dict:
    cfg = _parse_cluster_conf(CLUSTER_CONF_PATH)
    targets: list[str] = [n["name"] for n in cfg["db_nodes"]] + [n["name"] for n in cfg["lb_nodes"]]
    results: list[dict] = []
    for vm in targets:
        r = await _ssh_on_vm(vm, "sudo -n bash -s <<'EOF'\n" + _SCRIPTS_BODIES["common-setup.sh"] + "\nEOF", timeout=timeout)
        results.append({"host": vm, **r})
    return _aggregate_results(results)


async def _run_step_etcd_setup(timeout: int = 600) -> dict:
    cfg = _parse_cluster_conf(CLUSTER_CONF_PATH)
    targets = cfg["etcd_nodes"]
    results: list[dict] = []
    for vm in targets:
        r = await _ssh_on_vm(vm, "sudo -n bash -s <<'EOF'\n" + _SCRIPTS_BODIES["etcd-setup.sh"] + "\nEOF", timeout=timeout)
        results.append({"host": vm, **r})
    return _aggregate_results(results)


async def _run_step_pg_setup(timeout: int = 900) -> dict:
    cfg = _parse_cluster_conf(CLUSTER_CONF_PATH)
    targets = [n["name"] for n in cfg["db_nodes"]]
    results: list[dict] = []
    for vm in targets:
        r = await _ssh_on_vm(vm, "sudo -n bash -s <<'EOF'\n" + _SCRIPTS_BODIES["pg-setup.sh"] + "\nEOF", timeout=timeout)
        results.append({"host": vm, **r})
    return _aggregate_results(results)


async def _run_step_haproxy_setup(timeout: int = 600) -> dict:
    cfg = _parse_cluster_conf(CLUSTER_CONF_PATH)
    targets = [n["name"] for n in cfg["lb_nodes"]]
    results: list[dict] = []
    for vm in targets:
        r = await _ssh_on_vm(vm, "sudo -n bash -s <<'EOF'\n" + _SCRIPTS_BODIES["haproxy-setup.sh"] + "\nEOF", timeout=timeout)
        results.append({"host": vm, **r})
    return _aggregate_results(results)


async def _run_step_keepalived_setup(timeout: int = 600) -> dict:
    cfg = _parse_cluster_conf(CLUSTER_CONF_PATH)
    targets = [n["name"] for n in cfg["lb_nodes"]]
    results: list[dict] = []
    for vm in targets:
        r = await _ssh_on_vm(vm, "sudo -n bash -s <<'EOF'\n" + _SCRIPTS_BODIES["keepalived-setup.sh"] + "\nEOF", timeout=timeout)
        results.append({"host": vm, **r})
    return _aggregate_results(results)


async def _run_step_verify_cluster(timeout: int = 60) -> dict:
    """Hit Patroni REST API on each DB node and try patronictl on first one."""
    cfg = _parse_cluster_conf(CLUSTER_CONF_PATH)
    targets = cfg["db_nodes"]
    results: list[dict] = []
    leader_hint = ""
    for n in targets:
        ip = n["ip"]
        r = await _ssh_on_vm(n["name"],
                             f"curl -s --max-time 5 http://{ip}:8008/cluster || echo 'curl-failed'",
                             timeout=30)
        results.append({"host": n["name"], **r})
    # Also try patronictl list on the first DB node
    if targets:
        r2 = await _ssh_on_vm(targets[0]["name"],
                              "sudo -n /usr/local/bin/patronictl -c /etc/patroni/patroni.yml list 2>&1 | head -30 || true",
                              timeout=30)
        results.append({"host": targets[0]["name"] + " (patronictl)", **r2})
    return _aggregate_results(results)


async def _run_step_verify_vip(timeout: int = 60) -> dict:
    """Run a tiny read+write through the VIP from haproxy1 to prove end-to-end."""
    cfg = _parse_cluster_conf(CLUSTER_CONF_PATH)
    if not cfg["lb_nodes"]:
        return {"error": "no LB nodes in cluster.conf", "exit_code": 1,
                "stdout": "", "stderr": ""}
    vm = cfg["lb_nodes"][0]["name"]
    vipw = cfg["vip_write"]
    vportw = cfg["vip_port_write"]
    vipr  = cfg["vip_read"]
    vportr = cfg["vip_port_read"]
    cmd = (
        f"echo '--- VIP write endpoint ---'; "
        f"PGPASSWORD=Admin@123 psql -h {vipw} -p {vportw} -U admin -d postgres "
        f"   -c 'select pg_is_in_recovery() as is_replica, inet_server_port() as port;' 2>&1; "
        f"echo '--- VIP read endpoint ---'; "
        f"PGPASSWORD=Admin@123 psql -h {vipr} -p {vportr} -U admin -d postgres "
        f"   -c 'select pg_is_in_recovery() as is_replica, inet_server_port() as port;' 2>&1; "
    )
    r = await _ssh_on_vm(vm, cmd, timeout=timeout)
    return r


# Lazy-loaded cache of script bodies.  Read on first use to keep startup fast.
_SCRIPTS_BODIES: dict[str, str] = {}


def _load_script_body(name: str) -> str:
    if name not in _SCRIPTS_BODIES:
        fp = Path(SCRIPTS_DIR) / name
        if fp.exists():
            _SCRIPTS_BODIES[name] = fp.read_text()
        else:
            _SCRIPTS_BODIES[name] = ""
    return _SCRIPTS_BODIES[name]


def _aggregate_results(results: list[dict]) -> dict:
    """Combine a list of per-host {host, stdout, stderr, exit_code} into one dict."""
    all_ok = all(r.get("exit_code", 1) == 0 for r in results)
    out_lines: list[str] = []
    err_lines: list[str] = []
    for r in results:
        host = r.get("host", "?")
        out_lines.append(f"── {host} ──")
        out_lines.append(r.get("stdout", "") or "(no stdout)")
        if r.get("stderr"):
            err_lines.append(f"── {host} (stderr) ──")
            err_lines.append(r["stderr"])
    return {
        "exit_code": 0 if all_ok else 1,
        "stdout":    "\n".join(out_lines),
        "stderr":    "\n".join(err_lines),
        "hosts":     [r.get("host") for r in results],
    }


@app.get("/api/pg/cluster/conf")
async def api_pg_cluster_conf() -> dict:
    """Return parsed cluster.conf for the installer page."""
    try:
        return _parse_cluster_conf(CLUSTER_CONF_PATH)
    except FileNotFoundError:
        return {"error": f"cluster.conf not found at {CLUSTER_CONF_PATH}",
                "db_nodes": [], "lb_nodes": [], "etcd_nodes": [],
                "vip_write": "", "vip_read": "",
                "vip_port_write": 0, "vip_port_read": 0,
                "patroni_nodes": [],
                "raw": ""}


def _render_cluster_conf(cfg: dict) -> str:
    """Render a full cluster.conf from the parsed config dict.

    Preserves the original header/comments (everything before the first
    'DB_NODES=(' line). All editable values come from `cfg`; the derived
    helpers block is regenerated from scratch.
    """
    raw = cfg.get("_raw_header") or ""

    db_nodes = cfg.get("db_nodes") or []
    etcd_nodes = cfg.get("etcd_nodes") or []
    lb_nodes = cfg.get("lb_nodes") or []
    creds = cfg.get("credentials") or {}

    header = (cfg.get("_raw_header") or "").rstrip()

    # Strip a leading shebang if the stored header already has one — we
    # always re-emit the shebang ourselves so callers don't see it twice.
    if header.startswith("#!/"):
        header = header.split("\n", 1)[1].lstrip("\n").lstrip()

    lines: list[str] = []
    if header.strip():
        lines.append(header)
        lines.append("")

    lines.append("# ---------- DB nodes (Postgres + Patroni) ----------")
    lines.append(f"DB_NODES=({' '.join(n['name'] for n in db_nodes)})")
    lines.append("")
    lines.append("# postnode1 is always the initial leader candidate.")
    lines.append("# Each line: <shortname> <ip>")
    for n in db_nodes:
        lines.append(f'NODE_IP_{n["name"]}="{n["ip"]}"')
    lines.append("")
    lines.append("# ---------- etcd cluster (subset of DB_NODES) ----------")
    lines.append(f"ETCD_NODES=({' '.join(etcd_nodes)})")
    lines.append("")
    lines.append("# ---------- HAProxy / Keepalived nodes ----------")
    lines.append(f"LB_VMS=({' '.join(n['name'] for n in lb_nodes)})")
    lines.append("")
    lines.append("# Note: haproxy1/2 are Vagrant VM names; their in-guest hostnames are")
    lines.append("# pghaproxy1/pghaproxy2. These are the names written to /etc/hosts.")
    for n in lb_nodes:
        lines.append(f'NODE_IP_{n["name"]}="{n["ip"]}"')
        lines.append(f'NODE_HOST_{n["name"]}="{n.get("host", n["name"])}"')
    lines.append("")

    vip = cfg.get("vip") or {}
    lines.append("# ---------- VIP / shared subnet ----------")
    lines.append(f'VIP_WRITE="{cfg.get("vip_write", "")}"   # write endpoint (HAProxy -> Patroni leader)')
    lines.append(f'VIP_READ="{cfg.get("vip_read", "")}"    # read endpoint  (HAProxy -> replicas, same VIP)')
    lines.append(f'VIP_PORT_WRITE="{vip.get("port_write", 5000)}"')
    lines.append(f'VIP_PORT_READ="{vip.get("port_read", 5001)}"')
    lines.append(f'VIP_SUBNET_CIDR="{vip.get("subnet_cidr", "192.168.50.0/24")}"   # for HAProxy backends + keepalived unicast')
    lines.append(f'VIP_CIDR_LEN="{vip.get("cidr_len", "24")}"                   # mask length applied to VIP_WRITE in keepalived.conf')
    lines.append(f'KEEPALIVED_AUTH="{vip.get("auth", "pgtcluster")}"          # VRRP shared password')
    lines.append(f'KEEPALIVED_ROUTER_ID="{vip.get("router_id", "51")}"            # VRID (must match between peers)')
    lines.append(f'KEEPALIVED_PRIORITY_MASTER="{vip.get("priority_master", "110")}"')
    lines.append(f'KEEPALIVED_PRIORITY_BACKUP="{vip.get("priority_backup", "100")}"')
    lines.append("")

    lines.append("# ---------- Subnet helpers ----------")
    lines.append("# /24 subnet the DB nodes live on. Used by pg_hba.conf `host ... <subnet> md5`")
    lines.append("# and by the Vagrantfile for `private_network` ranges.")
    subnet = cfg.get("db_subnet") or {}
    lines.append(f'DB_SUBNET="{subnet.get("cidr", "192.168.32.0/16")}"')
    lines.append("")

    lines.append("# ---------- Derived helpers (do not edit by hand) ----------")
    lines.append("# Comma-separated lists used by Patroni / etcd / HAProxy.")
    lines.append("# bash 3.2 (macOS default) has no associative arrays — use ${!var} indirection")
    lines.append("# guarded with `:-` so that 'set -u' doesn't trip when a key is absent.")
    lines.append('_ip_of() { eval "echo \\"\\${NODE_IP_${1}:-}\\""; }')
    lines.append('_host_of() { eval "echo \\"\\${NODE_HOST_${1}:-}\\""; }')
    lines.append("")
    lines.append('_etcd_eps=""')
    lines.append('for _n in "${ETCD_NODES[@]}"; do')
    lines.append('  _ip="$(_ip_of "$_n")"')
    lines.append('  _etcd_eps="${_etcd_eps}${_ip}:2379,"')
    lines.append('done')
    lines.append('ETCD_ENDPOINTS="${_etcd_eps%,}"')
    lines.append("")
    lines.append('_patroni_lines=""')
    lines.append('for _n in "${DB_NODES[@]}"; do')
    lines.append('  _ip="$(_ip_of "$_n")"')
    lines.append('  _patroni_lines="${_patroni_lines}    server ${_n} ${_ip}:5432 maxconn 300 check port 8008')
    lines.append('"')
    lines.append('done')
    lines.append('PATRONI_BACKENDS="$(printf \'%s\' "${_patroni_lines}")"')
    lines.append("")
    lines.append("# Hosts file entries (one per line). Generated from NODE_IP_* + NODE_HOST_*.")
    lines.append('_hosts_entries=""')
    lines.append('for _n in "${DB_NODES[@]}" "${LB_VMS[@]}"; do')
    lines.append('  _ip="$(_ip_of "$_n")"')
    lines.append('  _host="$(_host_of "$_n")"')
    lines.append('  if [ -n "$_host" ] && [ "$_host" != "$_n" ]; then')
    lines.append('    _hosts_entries="${_hosts_entries}${_ip} ${_n} ${_host}')
    lines.append('"')
    lines.append('  else')
    lines.append('    _hosts_entries="${_hosts_entries}${_ip} ${_n}')
    lines.append('"')
    lines.append('  fi')
    lines.append('done')
    lines.append('HOSTS_ENTRIES="${_hosts_entries}"')
    lines.append("")

    lines.append("# ---------- Common Patroni / Postgres credentials ----------")
    lines.append(f'PG_SUPERUSER="{creds.get("pg_superuser", "postgres")}"')
    lines.append(f'PG_SUPERUSER_PASSWORD="{creds.get("pg_superuser_password", "Postgres@123")}"')
    lines.append(f'PG_REPL_USER="{creds.get("pg_repl_user", "replicator")}"')
    lines.append(f'PG_REPL_PASSWORD="{creds.get("pg_repl_password", "Replicator@123")}"')
    lines.append(f'PG_ADMIN_USER="{creds.get("pg_admin_user", "admin")}"')
    lines.append(f'PG_ADMIN_PASSWORD="{creds.get("pg_admin_password", "Admin@123")}"')
    lines.append(f'PG_DATABASE="{creds.get("pg_database", "postgres")}"')
    lines.append(f'PG_LISTEN_PORT="{creds.get("pg_listen_port", "5432")}"')
    lines.append("")
    lines.append(f'HAPROXY_STATS_USER="{creds.get("haproxy_stats_user", "admin")}"')
    lines.append(f'HAPROXY_STATS_PASSWORD="{creds.get("haproxy_stats_password", "admin@123")}"')
    lines.append("")
    lines.append(f'ETCD_CLUSTER_TOKEN="{creds.get("etcd_cluster_token", "pgvm-etcd-cluster-token")}"')
    lines.append(f'PATRONI_SCOPE="{creds.get("patroni_scope", "pat-cluster")}"')
    lines.append(f'PATRONI_NAMESPACE="{creds.get("patroni_namespace", "/service/")}"')

    # Add shebang so the file is a valid bash script.
    out = "#!/usr/bin/env bash\n" + "\n".join(lines) + "\n"
    return out


@app.put("/api/pg/cluster/conf")
async def api_pg_cluster_conf_update(payload: dict) -> dict:
    """Update cluster.conf from the editable form on the installer page.

    Accepts a JSON payload shaped like the GET response, plus any extra
    fields the editor exposes (vip.port_write, credentials.*, etc.).
    """
    try:
        current = _parse_cluster_conf(CLUSTER_CONF_PATH)
    except FileNotFoundError:
        return {"error": f"cluster.conf not found at {CLUSTER_CONF_PATH}"}

    merged = dict(current)
    merged.update(payload or {})

    db_nodes = payload.get("db_nodes") if isinstance(payload, dict) else None
    if db_nodes is None:
        db_nodes = current.get("db_nodes", [])
    db_nodes = [{"name": str(n["name"]).strip(), "ip": str(n["ip"]).strip()} for n in db_nodes]
    db_names = [n["name"] for n in db_nodes]
    if not db_names:
        return {"error": "at least one DB node is required"}

    raw_etcd = payload.get("etcd_nodes") if isinstance(payload, dict) else None
    if raw_etcd is None:
        raw_etcd = current.get("etcd_nodes", [])
    etcd_nodes = [str(n).strip() for n in raw_etcd if str(n).strip()]
    for e in etcd_nodes:
        if e not in db_names:
            return {"error": f"etcd node '{e}' is not in DB_NODES"}

    raw_lb = payload.get("lb_nodes") if isinstance(payload, dict) else None
    if raw_lb is None:
        raw_lb = current.get("lb_nodes", [])
    lb_nodes = []
    for n in raw_lb:
        lb_nodes.append({
            "name": str(n["name"]).strip(),
            "ip":   str(n["ip"]).strip(),
            "host": str(n.get("host") or n["name"]).strip(),
        })
    if not lb_nodes:
        return {"error": "at least one LB node is required"}

    new_cfg = {
        "db_nodes":   db_nodes,
        "etcd_nodes": etcd_nodes,
        "lb_nodes":   lb_nodes,
        "vip_write":  str(payload.get("vip_write", current.get("vip_write", ""))).strip(),
        "vip_read":   str(payload.get("vip_read",  current.get("vip_read",  ""))).strip(),
        "vip":        payload.get("vip", current.get("vip", {})),
        "credentials": payload.get("credentials", current.get("credentials", {})),
        "db_subnet":  payload.get("db_subnet", current.get("db_subnet", {})),
        "_raw_header": current.get("raw", "").split("DB_NODES=", 1)[0],
    }
    if not new_cfg["vip_write"] or not new_cfg["vip_read"]:
        return {"error": "VIP_WRITE and VIP_READ must both be set"}

    body = _render_cluster_conf(new_cfg)
    try:
        # Atomic-ish write: write to a sibling tmp, then rename.
        tmp = CLUSTER_CONF_PATH + ".tmp"
        with open(tmp, "w") as fh:
            fh.write(body)
        os.replace(tmp, CLUSTER_CONF_PATH)
    except Exception as e:
        return {"error": f"failed to write cluster.conf: {type(e).__name__}: {e}"}

    # Refresh parsed view so the response reflects the saved file.
    return _parse_cluster_conf(CLUSTER_CONF_PATH)


@app.get("/api/pg/cluster/scripts")
async def api_pg_cluster_scripts() -> dict:
    """List all *.sh in the installer directory, plus teardown.sh as a
    separate entry (since the install dir maps directly to scripts)."""
    scripts = _list_scripts()
    teardown: dict | None = None
    if os.path.exists(TEARDOWN_PATH):
        teardown = {"name": os.path.basename(TEARDOWN_PATH),
                    "size": os.path.getsize(TEARDOWN_PATH),
                    "path": TEARDOWN_PATH}
    # If teardown is also in the scripts list, dedupe so it appears once.
    seen = {s.get("name") for s in scripts}
    if teardown and teardown["name"] in seen:
        teardown = None
    return {"scripts": scripts, "teardown": teardown}


@app.get("/api/pg/cluster/scripts/{name}")
async def api_pg_cluster_script(name: str) -> dict:
    """Return contents of a single provisioning script."""
    try:
        if name == "teardown.sh":
            body = Path(TEARDOWN_PATH).read_text()
            return {"name": name, "body": body}
        body = _read_script(name)
        return {"name": name, "body": body}
    except HTTPException as e:
        return {"error": str(e.detail)}
    except Exception as e:
        return {"error": f"{type(e).__name__}: {e}"}


_STEP_RUNNERS = {
    "cluster-deploy":  (_run_step_cluster_deploy,    "vagrant up + provisioning",                  900),
    "common-setup":    (_run_step_common_setup,      "per-node deps (all 8 VMs)",                 600),
    "etcd":            (_run_step_etcd_setup,        "3-member etcd cluster",                     600),
    "pg":              (_run_step_pg_setup,          "PostgreSQL + Patroni (postnode1..6)",        900),
    "haproxy":         (_run_step_haproxy_setup,     "HAProxy (haproxy1 + haproxy2)",             600),
    "keepalived":      (_run_step_keepalived_setup,  "Keepalived VIP (haproxy1 + haproxy2)",      600),
    "verify-cluster":  (_run_step_verify_cluster,    "Patroni REST + patronictl check",            90),
    "verify-vip":      (_run_step_verify_vip,        "psql through VIP write+read endpoints",      90),
}


@app.post("/api/pg/cluster/install/{step}")
async def api_pg_cluster_install(step: str) -> dict:
    """Run a specific cluster-install step. See the page UI for the supported list."""
    if step not in _STEP_RUNNERS:
        return {"error": f"unknown step '{step}'. valid: {sorted(_STEP_RUNNERS)}",
                "exit_code": 2, "stdout": "", "stderr": ""}
    # Pre-load any script bodies we need so the SSH payload is ready.
    for sname in ("common-setup.sh", "etcd-setup.sh", "pg-setup.sh",
                  "haproxy-setup.sh", "keepalived-setup.sh"):
        _load_script_body(sname)
    runner, _desc, default_timeout = _STEP_RUNNERS[step]
    try:
        result = await runner(timeout=default_timeout)
    except Exception as e:
        return {"error": f"{type(e).__name__}: {e}", "exit_code": 1,
                "stdout": "", "stderr": ""}
    result.setdefault("step", step)
    return result


@app.post("/api/pg/cluster/install")
async def api_pg_cluster_install_all() -> dict:
    """Run every cluster-install step in order. Used by the Run-all button."""
    # Pre-load bodies up front
    for sname in ("common-setup.sh", "etcd-setup.sh", "pg-setup.sh",
                  "haproxy-setup.sh", "keepalived-setup.sh"):
        _load_script_body(sname)
    out: list[dict] = []
    for step, (runner, _desc, t) in _STEP_RUNNERS.items():
        try:
            r = await runner(timeout=t)
        except Exception as e:
            r = {"error": f"{type(e).__name__}: {e}", "exit_code": 1,
                 "stdout": "", "stderr": ""}
        r["step"] = step
        out.append(r)
        if r.get("exit_code", 0) != 0:
            out.append({"step": "_aborted", "exit_code": 1,
                        "stdout": f"aborting after failed step '{step}'", "stderr": ""})
            break
    return {"steps": out, "ok": all(s.get("exit_code", 0) == 0 for s in out)}


@app.post("/api/pg/cluster/install/teardown")
async def api_pg_cluster_teardown() -> dict:
    """Run teardown.sh on the host (vagrant destroy)."""
    if not os.path.exists(TEARDOWN_PATH):
        return {"error": f"teardown.sh not found at {TEARDOWN_PATH}",
                "exit_code": 1, "stdout": "", "stderr": ""}
    res = await _run_local_cmd(f"bash {shlex.quote(TEARDOWN_PATH)}", timeout=900, cwd=VAGRANT_ROOT)
    res["step"] = "teardown"
    return res


# ========================================================================
# Patroni failover / switchover operations
#
# These endpoints drive the Patroni-Setup dir (a snapshot of pglab's
# Vagrantfile + vagrant-configs/) and run vagrant ssh commands on the
# live VMs to:
#   - show current cluster state (status, leader, replicas)
#   - run a planned switchover (patronictl failover)
#   - simulate leader failure (systemctl stop patroni on the leader)
#   - restart Patroni on a single node or all nodes
#   - reinitialize a specific node
#   - run the pglab failover test (full 7-step HA test)
# ========================================================================

_FAILOVER_OPERATIONS: dict[str, dict] = {
    "status": {
        "title": "Cluster status",
        "desc":  "Show Patroni cluster, etcd, HAProxy, and VIP reachability.",
        "cmd":   "vagrant ssh {probe} -c \"sudo /usr/local/bin/patronictl -c /etc/patroni/patroni.yml list\"",
        "vm":    "probe",
        "timeout": 30,
    },
    "switchover": {
        "title": "Planned switchover",
        "desc":  "patronictl failover — promote a healthy replica to leader (graceful, no data loss).",
        "cmd":   "vagrant ssh {probe} -c \"sudo /usr/local/bin/patronictl -c /etc/patroni/patroni.yml failover --master {leader} --candidate {candidate} --force\"",
        "needs": ["leader", "candidate"],
        "timeout": 90,
    },
    "stop-leader": {
        "title": "Stop current leader (auto-failover)",
        "desc":  "Stop Patroni on the current leader; Patroni detects the loss and elects a new leader automatically.",
        "cmd":   "vagrant ssh {leader} -c \"sudo systemctl stop patroni\"",
        "needs": ["leader"],
        "post":  "sleep 35 && vagrant ssh {probe} -c \"sudo /usr/local/bin/patronictl -c /etc/patroni/patroni.yml list\"",
        "timeout": 90,
    },
    "start-leader": {
        "title": "Restart Patroni on previous leader",
        "desc":  "Bring Patroni back up on a node (joins as replica).",
        "cmd":   "vagrant ssh {node} -c \"sudo systemctl enable --now patroni\"",
        "needs": ["node"],
        "timeout": 60,
    },
    "restart-node": {
        "title": "Restart Patroni on a node",
        "desc":  "systemctl restart patroni on a specific node.",
        "cmd":   "vagrant ssh {node} -c \"sudo systemctl restart patroni\"",
        "needs": ["node"],
        "timeout": 60,
    },
    "restart-all": {
        "title": "Restart Patroni on every DB node",
        "desc":  "Iterate every DB node and systemctl restart patroni, then force {first} as leader.",
        "cmd":   "_loop_restart_all",
        "timeout": 180,
    },
    "reinitialize": {
        "title": "Reinitialize a node",
        "desc":  "patronictl reinit <node> --force — wipes + re-clones the chosen replica.",
        "cmd":   "vagrant ssh {node} -c \"sudo -u postgres /usr/local/bin/patronictl -c /etc/patroni/patroni.yml reinit {node} --force\"",
        "needs": ["node"],
        "timeout": 600,
    },
    "pglab-test": {
        "title": "Full HA failover test (pglab test)",
        "desc":  "Run the 7-step pglab failover test: detect leader, stop it, wait for election, write through VIP, restart leader, verify.",
        "cmd":   "vagrant ssh {probe} -c \"sudo /usr/local/bin/patronictl -c /etc/patroni/patroni.yml list\" && " \
                 "LEADER=$(vagrant ssh {probe} -c \"sudo /usr/local/bin/patronictl -c /etc/patroni/patroni.yml list -f tsv 2>/dev/null | awk -F'\\t' 'NR>1 && $4==\\\"Leader\\\" {print $2}'\" 2>/dev/null | tail -1 | tr -d '[:space:]') && " \
                 "echo \"==> Leader = $LEADER\" && " \
                 "vagrant ssh \"$LEADER\" -c \"sudo systemctl stop patroni\" && sleep 35 && " \
                 "vagrant ssh {probe} -c \"sudo /usr/local/bin/patronictl -c /etc/patroni/patroni.yml list\" && " \
                 "vagrant ssh \"$LEADER\" -c \"sudo systemctl start patroni\"",
        "timeout": 180,
    },
}


def _resolve_failover_placeholders(op_key: str, params: dict, cfg: dict) -> str:
    """Build the actual command from the operation template + caller params."""
    op = _FAILOVER_OPERATIONS[op_key]
    cmd = op["cmd"]
    if cmd == "_loop_restart_all":
        # Special-case: iterate every DB node.
        first = cfg["db_nodes"][0]["name"] if cfg.get("db_nodes") else "postnode1"
        lines = ["for n in " + " ".join(n["name"] for n in cfg.get("db_nodes", [])) + "; do",
                 "  vagrant ssh \"$n\" -c 'sudo systemctl restart patroni' || vagrant ssh \"$n\" -c 'sudo systemctl enable --now patroni';",
                 "done",
                 "sleep 8",
                 f'vagrant ssh {first} -c "sudo -u postgres /usr/local/bin/patronictl -c /etc/patroni/patroni.yml reinit {first} --force" || true',
                 "sleep 5",
                 f'vagrant ssh {first} -c "sudo /usr/local/bin/patronictl -c /etc/patroni/patroni.yml list"']
        return " && ".join(lines)
    probe = cfg["db_nodes"][0]["name"] if cfg.get("db_nodes") else "postnode1"
    needs = op.get("needs", [])
    placeholders = {"probe": probe}
    for need in needs:
        v = params.get(need) or ""
        if not v:
            return ""
        placeholders[need] = v
    try:
        rendered = cmd.format(**placeholders)
    except KeyError as e:
        return ""
    post = op.get("post")
    if post:
        rendered = f"{rendered} && {post.format(**placeholders)}"
    return rendered


@app.get("/api/pg/failover/operations")
async def api_pg_failover_operations() -> dict:
    """List every supported failover/switchover operation for the page UI."""
    cfg = _parse_cluster_conf(CLUSTER_CONF_PATH)
    ops: list[dict] = []
    for key, op in _FAILOVER_OPERATIONS.items():
        ops.append({
            "key": key,
            "title": op["title"],
            "desc": op["desc"],
            "needs": op.get("needs", []),
            "vm": op.get("vm"),
            "timeout": op.get("timeout", 60),
        })
    return {
        "operations": ops,
        "db_nodes":   cfg.get("db_nodes", []),
        "lb_nodes":   cfg.get("lb_nodes", []),
        "etcd_nodes": cfg.get("etcd_nodes", []),
        "vip_write":  cfg.get("vip_write"),
        "vip_read":   cfg.get("vip_read"),
        "vip_port_write": cfg.get("vip_port_write"),
        "vip_port_read":  cfg.get("vip_port_read"),
        "patroni_setup_dir": PATRONI_SETUP_DIR,
        "vagrant_root":      VAGRANT_ROOT,
    }


@app.post("/api/pg/failover/run/{operation}")
async def api_pg_failover_run(operation: str, params: dict) -> dict:
    """Run a failover/switchover operation defined above.

    `params` is the parsed query/body dict. Required keys depend on the
    operation (e.g. "leader", "candidate", "node"). Commands run from
    `VAGRANT_ROOT` so `vagrant ssh <vm>` resolves correctly.
    """
    if operation not in _FAILOVER_OPERATIONS:
        return {"error": f"unknown operation '{operation}'",
                "valid": sorted(_FAILOVER_OPERATIONS),
                "exit_code": 2, "stdout": "", "stderr": ""}

    op = _FAILOVER_OPERATIONS[operation]
    needs = op.get("needs", [])
    missing = [n for n in needs if not (params or {}).get(n)]
    if missing:
        return {"error": f"missing required parameter(s): {', '.join(missing)}",
                "exit_code": 2, "stdout": "", "stderr": ""}

    cfg = _parse_cluster_conf(CLUSTER_CONF_PATH)
    cmd = _resolve_failover_placeholders(operation, params or {}, cfg)
    if not cmd:
        return {"error": "could not build command — check node names",
                "exit_code": 2, "stdout": "", "stderr": ""}

    timeout = op.get("timeout", 60)
    res = await _run_local_cmd(cmd, timeout=timeout, cwd=VAGRANT_ROOT)
    res["operation"] = operation
    res["params"]    = params or {}
    res["command"]   = cmd
    return res


@app.get("/api/pg/cluster/leader")
async def api_pg_cluster_leader() -> dict:
    """Return the current Patroni leader name + IP (parsed from patronictl list)."""
    cfg = _parse_cluster_conf(CLUSTER_CONF_PATH)
    probe = cfg["db_nodes"][0]["name"] if cfg.get("db_nodes") else "postnode1"
    cmd = (
        f"vagrant ssh {shlex.quote(probe)} -c "
        f"\"sudo /usr/local/bin/patronictl -c /etc/patroni/patroni.yml list -f tsv 2>/dev/null | "
        f"awk -F'\\t' 'NR>1 && $4==\\\"Leader\\\" {{print $2}}'\""
    )
    res = await _run_local_cmd(cmd, timeout=30, cwd=VAGRANT_ROOT)
    leader = (res.get("stdout") or "").strip().splitlines()[-1].strip() if res.get("exit_code") == 0 else ""
    ip = ""
    if leader:
        for n in cfg.get("db_nodes", []):
            if n["name"] == leader:
                ip = n["ip"]
                break
    replicas = []
    cmd_repl = (
        f"vagrant ssh {shlex.quote(probe)} -c "
        f"\"sudo /usr/local/bin/patronictl -c /etc/patroni/patroni.yml list -f tsv 2>/dev/null | "
        f"awk -F'\\t' 'NR>1 && $4==\\\"Replica\\\" {{print $2}}'\""
    )
    res2 = await _run_local_cmd(cmd_repl, timeout=30, cwd=VAGRANT_ROOT)
    if res2.get("exit_code") == 0:
        replicas = [r.strip() for r in (res2.get("stdout") or "").splitlines() if r.strip()]
    return {"leader": leader, "leader_ip": ip, "replicas": replicas,
            "probe": probe, "stdout": res.get("stdout"), "exit_code": res.get("exit_code")}


# ========================================================================
# Patroni-Setup Hub: pglab + pglab_nodes.sh wrappers
#
# The hub page at /patroni-setup.html exposes every pglab subcommand and
# every pglab_nodes.sh subcommand as a button on a tabbed UI. The
# underlying commands run from the Patroni-Setup dir (the self-contained
# snapshot of pglab, pglab_nodes.sh, Vagrantfile, and vagrant-configs/).
# This way the dashboard can drive a complete cluster lifecycle from a
# single, location-independent bundle.
# ========================================================================

_PGLAB_BIN    = os.path.join(PATRONI_SETUP_DIR, "pglab")
_PGLAB_NODES  = os.path.join(PATRONI_SETUP_DIR, "pglab_nodes.sh")


_PGLAB_OPERATIONS: dict[str, dict] = {
    # LIFECYCLE
    "up":       {"title": "pglab up",        "desc": "Boot all VMs (vagrant up).",
                 "cmd":  "up",            "group": "lifecycle",   "timeout": 900},
    "down":     {"title": "pglab down",      "desc": "Halt all VMs (state preserved).",
                 "cmd":  "down",          "group": "lifecycle",   "timeout": 300},
    "deploy":   {"title": "pglab deploy",    "desc": "Full provisioning (vagrant up + per-VM setup, ~25 min first time).",
                 "cmd":  "deploy",        "group": "lifecycle",   "timeout": 1800},
    "teardown": {"title": "pglab teardown",  "desc": "Destroy VMs + clean host-only networks.",
                 "cmd":  "teardown",      "group": "lifecycle",   "timeout": 900},
    "reset":    {"title": "pglab reset",     "desc": "teardown + deploy from scratch (one-shot recovery).",
                 "cmd":  "reset",         "group": "lifecycle",   "timeout": 2700, "destructive": True},
    # INSPECTION
    "status":   {"title": "pglab status",    "desc": "VM state + etcd + Patroni + HAProxy + VIP.",
                 "cmd":  "status",        "group": "inspection",  "timeout": 60},
    "test":     {"title": "pglab test",      "desc": "HA failover test (stop leader, verify replica takes over).",
                 "cmd":  "test",          "group": "inspection",  "timeout": 180},
    "console":  {"title": "pglab console",   "desc": "Open psql via the VIP (read-only session — stream stdout).",
                 "cmd":  "console",       "group": "inspection",  "timeout": 30, "interactive": True},
    "ssh":      {"title": "pglab ssh <node>","desc": "Open an interactive SSH session to a VM (stream).",
                 "cmd":  "ssh",           "group": "inspection",  "needs": ["node"],
                 "timeout": 30, "interactive": True},
    "logs":     {"title": "pglab logs <node> [service]",
                 "desc":  "Tail journalctl on a node for a service (default: patroni).",
                 "cmd":   "logs",         "group": "inspection",  "needs": ["node", "service"],
                 "timeout": 30, "interactive": True},
}

_PGLAB_NODES_OPERATIONS: dict[str, dict] = {
    "start_cluster":  {"title": "start_cluster",  "desc": "Boot all VMs + start patroni on every DB node + force leader election.",
                       "cmd":  "start_cluster",   "group": "fine_grained", "timeout": 900},
    "stop_cluster":   {"title": "stop_cluster",   "desc": "Stop patroni on every node + halt VMs (state preserved).",
                       "cmd":  "stop_cluster",    "group": "fine_grained", "timeout": 300},
    "start_leader":   {"title": "start_leader [node]", "desc": "Boot VMs + start patroni + force this node as leader (default: first DB node).",
                       "cmd":  "start_leader",    "group": "fine_grained", "needs": ["node"],
                       "timeout": 180},
    "stop_leader":    {"title": "stop_leader",    "desc": "Stop patroni on the current leader (auto-failover).",
                       "cmd":  "stop_leader",     "group": "fine_grained", "timeout": 120},
    "start_replica":  {"title": "start_replica <node>", "desc": "Boot VMs + start patroni on a single node (joins as replica).",
                       "cmd":  "start_replica",   "group": "fine_grained", "needs": ["node"],
                       "timeout": 120},
    "stop_replica":   {"title": "stop_replica <node>",  "desc": "Stop patroni on a single node.",
                       "cmd":  "stop_replica",    "group": "fine_grained", "needs": ["node"],
                       "timeout": 60},
    "restart_all":    {"title": "restart_all",    "desc": "Restart patroni on every DB node + force first node as leader.",
                       "cmd":  "restart_all",     "group": "fine_grained", "timeout": 240},
    "wipe_cluster":   {"title": "wipe_cluster",   "desc": "teardown + redeploy from scratch (DESTROYS all VMs, ~25 min).",
                       "cmd":  "wipe_cluster",    "group": "fine_grained", "timeout": 2700, "destructive": True},
}


def _run_pglab(command: str, extra_args: list[str], timeout: int, interactive: bool = False) -> dict:
    """Run a pglab (or pglab_nodes.sh) subcommand and return stdout/stderr."""
    args = [shlex.quote(a) for a in extra_args if a]
    if interactive:
        # Interactive commands (console/ssh/logs) tail journalctl / interactive psql.
        # We run with a short timeout and just return whatever was streamed.
        cmd = f"bash {_PGLAB_BIN} {shlex.quote(command)} {' '.join(args)}"
    else:
        cmd = f"bash {_PGLAB_BIN} {shlex.quote(command)} {' '.join(args)}"
    return {"command": cmd}


@app.get("/api/pg/pglab/operations")
async def api_pg_pglab_operations() -> dict:
    """Catalog of every pglab + pglab_nodes.sh operation the hub UI can render."""
    cfg = _parse_cluster_conf(CLUSTER_CONF_PATH)
    pglab_ops = []
    for key, op in _PGLAB_OPERATIONS.items():
        pglab_ops.append({
            "key": key, "title": op["title"], "desc": op["desc"],
            "group": op["group"], "needs": op.get("needs", []),
            "timeout": op.get("timeout", 60),
            "destructive": op.get("destructive", False),
            "interactive": op.get("interactive", False),
        })
    nodes_ops = []
    for key, op in _PGLAB_NODES_OPERATIONS.items():
        nodes_ops.append({
            "key": key, "title": op["title"], "desc": op["desc"],
            "group": op["group"], "needs": op.get("needs", []),
            "timeout": op.get("timeout", 60),
            "destructive": op.get("destructive", False),
        })
    return {
        "pglab_ops":     pglab_ops,
        "pglab_nodes_ops": nodes_ops,
        "db_nodes":      cfg.get("db_nodes", []),
        "lb_nodes":      cfg.get("lb_nodes", []),
        "etcd_nodes":    cfg.get("etcd_nodes", []),
        "vip_write":     cfg.get("vip_write"),
        "vip_read":      cfg.get("vip_read"),
        "vip_port_write": cfg.get("vip_port_write"),
        "vip_port_read":  cfg.get("vip_port_read"),
        "patroni_setup_dir": PATRONI_SETUP_DIR,
        "vagrant_root":      VAGRANT_ROOT,
    }


@app.post("/api/pg/pglab/run/{command}")
async def api_pg_pglab_run(command: str, params: dict) -> dict:
    """Run a single `pglab <command> [args...]` invocation."""
    if command not in _PGLAB_OPERATIONS:
        return {"error": f"unknown pglab command '{command}'",
                "valid": sorted(_PGLAB_OPERATIONS), "exit_code": 2,
                "stdout": "", "stderr": ""}
    op = _PGLAB_OPERATIONS[command]
    needs = op.get("needs", [])
    missing = [n for n in needs if not (params or {}).get(n)]
    if missing:
        return {"error": f"missing required parameter(s): {', '.join(missing)}",
                "exit_code": 2, "stdout": "", "stderr": ""}

    extra = []
    for need in needs:
        v = (params or {}).get(need)
        if v:
            extra.append(str(v))
    timeout = op.get("timeout", 60)

    cmd = f"bash {_PGLAB_BIN} {shlex.quote(command)} " + " ".join(shlex.quote(a) for a in extra)
    res = await _run_local_cmd(cmd, timeout=timeout, cwd=PATRONI_SETUP_DIR)
    res["operation"] = command
    res["params"]    = params or {}
    res["command"]   = cmd
    res["tool"]      = "pglab"
    return res


@app.post("/api/pg/pglab/run-nodes/{command}")
async def api_pg_pglab_run_nodes(command: str, params: dict) -> dict:
    """Run a single `pglab_nodes.sh <command> [args...]` invocation."""
    if command not in _PGLAB_NODES_OPERATIONS:
        return {"error": f"unknown pglab_nodes.sh command '{command}'",
                "valid": sorted(_PGLAB_NODES_OPERATIONS), "exit_code": 2,
                "stdout": "", "stderr": ""}
    op = _PGLAB_NODES_OPERATIONS[command]
    needs = op.get("needs", [])
    missing = [n for n in needs if not (params or {}).get(n)]
    if missing:
        return {"error": f"missing required parameter(s): {', '.join(missing)}",
                "exit_code": 2, "stdout": "", "stderr": ""}

    extra = []
    for need in needs:
        v = (params or {}).get(need)
        if v:
            extra.append(str(v))
    timeout = op.get("timeout", 60)

    cmd = f"bash {_PGLAB_NODES} {shlex.quote(command)} " + " ".join(shlex.quote(a) for a in extra)
    res = await _run_local_cmd(cmd, timeout=timeout, cwd=PATRONI_SETUP_DIR)
    res["operation"] = command
    res["params"]    = params or {}
    res["command"]   = cmd
    res["tool"]      = "pglab_nodes"
    return res


@app.get("/api/pg/pglab/status")
async def api_pg_pglab_status() -> dict:
    """Quick status: VM state + leader + VIP reachability, no ssh required."""
    cfg = _parse_cluster_conf(CLUSTER_CONF_PATH)
    vms = [n["name"] for n in cfg.get("db_nodes", [])] + [n["name"] for n in cfg.get("lb_nodes", [])]

    vm_state: dict[str, str] = {}
    for vm in vms:
        cmd = f"cd {shlex.quote(VAGRANT_ROOT)} && vagrant status {shlex.quote(vm)} 2>&1 | awk -v v={shlex.quote(vm)} '/^$/{exit}/{{print tolower($0)}}' | head -1"
        res = await _run_local_cmd(cmd, timeout=15)
        vm_state[vm] = (res.get("stdout") or "").strip() or "unknown"

    vip_write = cfg.get("vip_write", "")
    vip_read  = cfg.get("vip_read", "")
    vip_pw    = str(cfg.get("vip_port_write", "5000"))
    vip_pr    = str(cfg.get("vip_port_read", "5001"))

    # Use a tiny subprocess probe so we can fail fast without ssh/vagrant.
    import subprocess as _sp
    def _probe(ip, port):
        try:
            out = _sp.run(["/usr/bin/nc", "-z", "-G", "2", ip, port],
                           capture_output=True, timeout=3)
            return "reachable" if out.returncode == 0 else "unreachable"
        except Exception:
            return "unknown"

    leader = await api_pg_cluster_leader()
    return {
        "vms":          vm_state,
        "vip_write":    vip_write, "vip_write_status": _probe(vip_write, vip_pw),
        "vip_read":     vip_read,  "vip_read_status":  _probe(vip_read,  vip_pr),
        "leader":       leader.get("leader", ""),
        "leader_ip":    leader.get("leader_ip", ""),
        "replicas":     leader.get("replicas", []),
        "db_nodes":     cfg.get("db_nodes", []),
        "lb_nodes":     cfg.get("lb_nodes", []),
    }


@app.get("/api/pg/pglab/logs/{node}")
async def api_pg_pglab_logs(node: str, service: str = Query(default="patroni"),
                            lines: int = Query(default=200, ge=10, le=5000)) -> dict:
    """Tail journalctl for a service on a node (last N lines)."""
    cfg = _parse_cluster_conf(CLUSTER_CONF_PATH)
    all_nodes = {n["name"] for n in cfg.get("db_nodes", [])} | {n["name"] for n in cfg.get("lb_nodes", [])}
    if node not in all_nodes:
        return {"error": f"unknown node '{node}'", "valid": sorted(all_nodes),
                "exit_code": 2, "stdout": "", "stderr": ""}
    cmd = (
        f"vagrant ssh {shlex.quote(node)} -c "
        f"\"sudo journalctl -u {shlex.quote(service)} -n {int(lines)} --no-pager\""
    )
    res = await _run_local_cmd(cmd, timeout=30, cwd=VAGRANT_ROOT)
    res["node"]    = node
    res["service"] = service
    return res


# ========================================================================
# Provision a new cluster directory
#
# This endpoint copies the entire self-contained Patroni-Setup bundle
# (Vagrantfile + pglab + pglab_nodes.sh + vagrant-configs/) into a new
# directory so the user can spin up a brand-new cluster from that path
# with `vagrant up` and `bash pglab deploy`. The new directory is fully
# location-independent: every script uses `$(dirname "$0")` to anchor
# itself, so the same files work from any path on disk.
# ========================================================================

class ProvisionBody(BaseModel):
    target_dir: str = Field(..., description="Absolute path where the new cluster dir will be created.")
    overwrite:  bool = Field(default=False, description="If true, allow creating the dir even if it exists and is non-empty.")


@app.post("/api/pg/pglab/provision")
async def api_pg_pglab_provision(body: ProvisionBody) -> dict:
    """Create a new directory and copy the Patroni-Setup bundle into it."""
    raw = (body.target_dir or "").strip()
    if not raw:
        return {"error": "target_dir is required", "exit_code": 2}

    # Expand ~ and normalize
    target = Path(os.path.expanduser(raw)).resolve()
    setup  = Path(PATRONI_SETUP_DIR).resolve()

    # Safety: target must be absolute, must not be inside Patroni-Setup/
    if not raw.startswith("/") and not raw.startswith("~"):
        return {"error": f"target_dir must be an absolute path (got '{raw}')", "exit_code": 2}
    if target == setup or setup in target.parents:
        return {"error": f"target_dir cannot be inside the Patroni-Setup bundle ({setup})",
                "exit_code": 2}
    if not target.parent.exists():
        return {"error": f"parent directory does not exist: {target.parent}", "exit_code": 2}

    # Refuse to overwrite by default
    if target.exists():
        try:
            existing = list(target.iterdir())
        except PermissionError:
            return {"error": f"cannot read target_dir: {target}", "exit_code": 2}
        if existing and not body.overwrite:
            return {"error": f"target_dir already exists and is non-empty: {target}",
                    "hint":   "pass overwrite=true to populate it",
                    "existing": [p.name for p in existing[:20]],
                    "exit_code": 2}

    # What we copy: Vagrantfile + pglab + pglab_nodes.sh + vagrant-configs/
    required = ["Vagrantfile", "pglab", "pglab_nodes.sh", "vagrant-configs"]
    missing_src = [n for n in required if not (setup / n).exists()]
    if missing_src:
        return {"error": f"Patroni-Setup bundle is missing required entries: {missing_src}",
                "bundle":  str(setup), "exit_code": 2}

    try:
        target.mkdir(parents=True, exist_ok=True)
        copied: list[str] = []
        for entry in required:
            src = setup / entry
            dst = target / entry
            if src.is_dir():
                # Recursive copy preserving permissions via cp -pR
                rc = _run_local_cmd_sync(f"cp -pR {shlex.quote(str(src))} {shlex.quote(str(dst))}", timeout=120)
                if rc.get("exit_code", 0) != 0:
                    return {"error": f"failed to copy {entry}: {rc.get('stderr','')}",
                            "exit_code": rc.get("exit_code", 1)}
            else:
                rc = _run_local_cmd_sync(f"cp -p {shlex.quote(str(src))} {shlex.quote(str(dst))}", timeout=30)
                if rc.get("exit_code", 0) != 0:
                    return {"error": f"failed to copy {entry}: {rc.get('stderr','')}",
                            "exit_code": rc.get("exit_code", 1)}
            copied.append(entry)
    except Exception as e:
        return {"error": f"copy failed: {e}", "exit_code": 1}

    # Optional: if the user passes a path that already had a cluster.conf
    # with different credentials, leave it as-is. They can edit via the
    # dashboard's cluster.conf editor or by hand.
    listing = []
    for p in sorted(target.iterdir()):
        if p.is_dir():
            listing.append({"name": p.name + "/", "kind": "dir", "size": 0})
        else:
            try:
                listing.append({"name": p.name, "kind": "file",
                                "size": p.stat().st_size})
            except OSError:
                listing.append({"name": p.name, "kind": "file", "size": 0})

    return {
        "ok": True,
        "target_dir": str(target),
        "bundle": str(setup),
        "copied": copied,
        "listing": listing,
        "next_steps": [
            f"cd {target}",
            "vagrant up                                  # boot the VMs",
            "bash pglab deploy                           # full provisioning (~25 min)",
            "bash pglab status                           # verify cluster",
            "# OR one-shot:",
            "bash pglab reset                            # teardown + deploy from scratch",
        ],
    }


def _run_local_cmd_sync(cmd: str, timeout: int = 60) -> dict:
    """Synchronous variant of _run_local_cmd used by the provision endpoint."""
    import subprocess as _sp
    try:
        out = _sp.run(["bash", "-c", cmd], capture_output=True, text=True, timeout=timeout)
        return {"exit_code": out.returncode, "stdout": out.stdout, "stderr": out.stderr}
    except _sp.TimeoutExpired:
        return {"exit_code": 124, "stdout": "", "stderr": f"timeout after {timeout}s"}
# ---- existing /api/pg/install and friends ------------------------------

@app.post("/api/pg/install")
async def api_pg_install(host: Optional[str] = Query(default=None),
                         with_patroni: bool = Query(default=True)) -> dict:
    h = _resolve_host(host)
    return await pg_client.install_pg17_async(h, with_patroni=with_patroni)


@app.post("/api/pg/install/custom")
async def api_pg_install_custom(
    host: Optional[str] = Query(default=None),
    version: str = Query(default="17"),
    location: str = Query(default="/var/lib/pgsql"),
    port: int = Query(default=5432),
    extra_cmd: str = Query(default=""),
    with_patroni: bool = Query(default=False),
) -> dict:
    """Parameterized install wizard: pick host, version, PGDATA location,
    port, and an optional free-form shell snippet.  Returns the full
    command output for the UI to display.
    """
    h = _resolve_host(host)
    return await pg_client.install_pg_custom_async(
        h, version=version, location=location, port=port,
        extra_cmd=extra_cmd, with_patroni=with_patroni,
    )


@app.post("/api/pg/patroni/setup")
async def api_pg_patroni_setup(host: Optional[str] = Query(default=None),
                                etcd_hosts: str = Query(default="127.0.0.1:2379"),
                                scope: str = Query(default="pg-cluster")) -> dict:
    h = _resolve_host(host)
    return await pg_client.setup_patroni_async(h, etcd_hosts, scope)


@app.post("/api/pg/haproxy/setup")
async def api_pg_haproxy_setup(host: Optional[str] = Query(default=None)) -> dict:
    h = _resolve_host(host)
    backends = [f"{n['host']}:{pg_client.PATRONI_PORT}" for n in hosts_mod.list_hosts()]
    return await pg_client.setup_haproxy_async(h, backends)


@app.post("/api/pg/clone")
async def api_pg_clone(host: Optional[str] = Query(default=None),
                       source_db: str = Query(...), target_db: str = Query(...)) -> dict:
    h = _resolve_host(host)
    return await pg_client.clone_db_async(h, source_db, target_db)


@app.post("/api/pg/upgrade")
async def api_pg_upgrade(host: Optional[str] = Query(default=None),
                         target_version: str = Query(default="17")) -> dict:
    h = _resolve_host(host)
    return await pg_client.upgrade_pg_async(h, target_version)


@app.post("/api/pg/reboot")
async def api_pg_reboot(host: Optional[str] = Query(default=None)) -> dict:
    h = _resolve_host(host)
    return await pg_client.reboot_node_async(h)


@app.post("/api/pg/service")
async def api_pg_service(host: Optional[str] = Query(default=None),
                          service: str = Query(...), action: str = Query(...)) -> dict:
    h = _resolve_host(host)
    return await pg_client.service_action_async(h, service, action)


# --- monitoring views ---------------------------------------------------

@app.get("/api/pg/databases")
async def api_pg_databases(host: Optional[str] = Query(default=None)) -> dict:
    h = _resolve_host(host)
    return await pg_client.list_databases_async(h)


@app.get("/api/pg/schemas")
async def api_pg_schemas(host: Optional[str] = Query(default=None),
                          dbname: str = Query(default="postgres")) -> dict:
    h = _resolve_host(host)
    return await pg_client.list_schemas_async(h, dbname)


@app.get("/api/pg/tables")
async def api_pg_tables(host: Optional[str] = Query(default=None),
                        schema: str = Query(default="public"),
                        dbname: str = Query(default="postgres")) -> dict:
    h = _resolve_host(host)
    return await pg_client.list_tables_async(h, schema, dbname)


class SQLBody(BaseModel):
    sql: str
    host: Optional[str] = None
    dbname: Optional[str] = "postgres"


@app.post("/api/pg/exec")
async def api_pg_exec(body: SQLBody) -> dict:
    h = _resolve_host(body.host)
    return await pg_client.execute_sql_async(h, body.sql, body.dbname or "postgres")


@app.get("/api/pg/activity")
async def api_pg_activity(host: Optional[str] = Query(default=None),
                          dbname: str = Query(default="postgres")) -> dict:
    h = _resolve_host(host)
    return await pg_client.activity_async(h, dbname)


@app.post("/api/pg/cancel")
async def api_pg_cancel(host: Optional[str] = Query(default=None),
                         pid: int = Query(...), mode: str = Query(default="cancel")) -> dict:
    h = _resolve_host(host)
    return await pg_client.kill_pid_async(h, pid, mode)


@app.get("/api/pg/wait_events")
async def api_pg_wait_events(host: Optional[str] = Query(default=None),
                              dbname: str = Query(default="postgres")) -> dict:
    h = _resolve_host(host)
    return await pg_client.wait_events_async(h, dbname)


@app.get("/api/pg/locks")
async def api_pg_locks(host: Optional[str] = Query(default=None),
                        dbname: str = Query(default="postgres")) -> dict:
    h = _resolve_host(host)
    return await pg_client.locks_async(h, dbname)


@app.get("/api/pg/replication")
async def api_pg_replication(host: Optional[str] = Query(default=None),
                              dbname: str = Query(default="postgres")) -> dict:
    h = _resolve_host(host)
    return await pg_client.replication_async(h, dbname)


@app.get("/api/pg/wal")
async def api_pg_wal(host: Optional[str] = Query(default=None),
                      dbname: str = Query(default="postgres")) -> dict:
    h = _resolve_host(host)
    return await pg_client.wal_stats_async(h, dbname)


@app.get("/api/pg/progress")
async def api_pg_progress(host: Optional[str] = Query(default=None),
                          dbname: str = Query(default="postgres")) -> dict:
    h = _resolve_host(host)
    return await pg_client.progress_async(h, dbname)


# ----------------------------------------------------------------------
# Top Activities (Oracle-OMS style) and SQL Execution Analyzer
# ----------------------------------------------------------------------

from dashboard import pg_top_activities as top_act_mod


@app.get("/api/pg/top_activities")
async def api_pg_top_activities(host: Optional[str] = Query(default=None),
                                dbname: str = Query(default="postgres"),
                                limit: int = Query(default=50)) -> dict:
    """Return currently-running queries on a single pgnode (default leader)."""
    if host:
        h = _resolve_host(host)
    else:
        from dashboard.pg_ai import _leader_node
        h = _leader_node()
    return await top_act_mod.top_activities_async(h, dbname=dbname, limit=limit)


@app.get("/api/pg/top_activities/cluster")
async def api_pg_top_activities_cluster(dbname: str = Query(default="postgres"),
                                         limit: int = Query(default=25)) -> dict:
    """Return running queries across all pgnodes + a cluster-wide hot list."""
    return await top_act_mod.cluster_top_activities_async(dbname=dbname,
                                                          limit_per_node=limit)


@app.get("/api/pg/leader")
async def api_pg_leader() -> dict:
    """Return the current Patroni leader's name + ssh target.

    Used by the SQL Execution Analyzer UI to default its host selector to
    the leader, which is the only node where DDL (CREATE INDEX, etc.) is
    legal in a Patroni cluster.  The query is sync because it is bounded
    by a 2 s per-node timeout inside `_leader_node()`.
    """
    h = pg_ai._leader_node()
    return {
        "name":        h.get("name", ""),
        "host":        h.get("host", ""),
        "role":        h.get("_resolved_role", ""),
    }


class SQLExecBody(BaseModel):
    sql: str
    host: Optional[str] = None
    dbname: Optional[str] = "postgres"
    model: Optional[str] = None  # override Ollama model for the AI endpoint
    issue: Optional[str] = None  # free-form text appended to the Ollama prompt


@app.post("/api/pg/explain")
async def api_pg_explain(body: SQLExecBody) -> dict:
    """Run EXPLAIN (ANALYZE, BUFFERS, VERBOSE, SETTINGS) on the leader
    (or a requested host) and return a flattened plan tree."""
    if body.host:
        h = _resolve_host(body.host)
    else:
        from dashboard.pg_ai import _leader_node
        h = _leader_node()
    return await top_act_mod.explain_analyze_async(h, body.dbname or "postgres",
                                                   body.sql)


@app.post("/api/pg/explain/ai")
async def api_pg_explain_ai(body: SQLExecBody,
                            model: Optional[str] = Query(default=None)) -> dict:
    """Run EXPLAIN and ask Ollama for multiple tuning recommendations."""
    if body.host:
        h = _resolve_host(body.host)
    else:
        from dashboard.pg_ai import _leader_node
        h = _leader_node()
    plan = await top_act_mod.explain_analyze_async(h, body.dbname or "postgres",
                                                   body.sql)
    if not plan.get("ok"):
        return {"ok": False, "error": plan.get("error", "EXPLAIN failed"),
                "plan": plan, "recommendations": []}
    # Prefer the body's model if the client sent one, else fall back to the
    # ?model= query-string override.
    chosen_model = body.model or model
    plan["_node"] = h
    recs = await top_act_mod.explain_ai_recommendations_async(
        body.sql, plan, model=chosen_model, dbname=body.dbname or "postgres",
        issue=body.issue,
    )
    recs["plan_summary"] = plan.get("summary", {})
    recs["plan"] = plan
    return recs


# ----------------------------------------------------------------------
# Apply a recommendation (DDL) and re-analyze the same SQL afterwards.
# Mirrors Oracle's SQL Tuning Advisor:  implement the suggested change,
# then re-run EXPLAIN (ANALYZE) + Ollama to confirm the new plan and
# surface any remaining recommendations.
# ----------------------------------------------------------------------

# Whitelist of statement prefixes the apply endpoint is allowed to run.
# Anything not starting with one of these is rejected to keep the
# "Apply" button from being a footgun (no TRUNCATE / DROP DATABASE /
# rm -rf style accidents).  Comments are stripped before checking.
import re as _re_apply
_APPLY_ALLOWED_PREFIXES = (
    "CREATE ", "ALTER ", "DROP ",       # schema changes
    "VACUUM", "ANALYZE", "REINDEX",     # maintenance
    "SET ",                             # session GUC (e.g. SET work_mem)
    "GRANT ", "REVOKE ",                # privileges
    "EXPLAIN ",                         # no-op apply (used for testing)
)


def _apply_guard(sql: str) -> Optional[str]:
    """Return None if safe, else a human-readable rejection reason."""
    s = _re_apply.sub(r"^\s*--.*?$|/\*.*?\*/", "", sql, flags=_re_apply.DOTALL).strip()
    # Take the first significant word
    head = s.split(None, 1)[0].upper() if s else ""
    if not s:
        return "empty statement"
    if not s.endswith(";"):
        return "statement must end with a semicolon"
    for p in _APPLY_ALLOWED_PREFIXES:
        if head.startswith(p.rstrip()) or s.upper().startswith(p):
            return None
    return (f"statement type '{head}' is not allowed by the apply guard; "
            f"allowed: {', '.join(_APPLY_ALLOWED_PREFIXES)}")


class ApplyBody(BaseModel):
    sql: str
    host: Optional[str] = None
    dbname: Optional[str] = "postgres"
    category: Optional[str] = None   # for logging/tracing only
    title:    Optional[str] = None


# ---------------------------------------------------------------------------
# Backup & Recovery (pg_basebackup / pg_dump / pg_restore / barman)
# ---------------------------------------------------------------------------

class BaseBackupBody(BaseModel):
    host: str
    target: Optional[str] = ""           # remote dir; auto if empty
    label: Optional[str] = "dashboard_basebackup"
    compress: Optional[bool] = False
    checkpoint: Optional[str] = "fast"   # fast|spread
    wal_method: Optional[str] = "stream" # stream|fetch|none
    rate_mbps: Optional[int] = 0
    progress: Optional[bool] = False
    timeout_s: Optional[int] = 1800


class DumpBody(BaseModel):
    host: str
    dbname: str = "postgres"
    schemas: Optional[list[str]] = None
    tables: Optional[list[str]] = None
    exclude_schemas: Optional[list[str]] = None
    exclude_tables: Optional[list[str]] = None
    format: Optional[str] = "custom"     # plain|custom|directory|tar
    output_file: Optional[str] = ""
    output_dir: Optional[str] = ""
    compress: Optional[int] = 0          # 0-9
    data_only: Optional[bool] = False
    schema_only: Optional[bool] = False
    no_owner: Optional[bool] = False
    no_privileges: Optional[bool] = False
    create: Optional[bool] = False
    clean: Optional[bool] = False
    insert_columns: Optional[bool] = False
    jobs: Optional[int] = 0
    extra: Optional[str] = ""
    timeout_s: Optional[int] = 1800


class RestoreBody(BaseModel):
    host: str
    input_path: str
    target_db: Optional[str] = ""
    dbname: Optional[str] = ""
    format: Optional[str] = "auto"       # auto|plain|custom|directory|tar
    clean: Optional[bool] = False
    create: Optional[bool] = False
    no_owner: Optional[bool] = False
    no_privileges: Optional[bool] = False
    data_only: Optional[bool] = False
    schema_only: Optional[bool] = False
    jobs: Optional[int] = 0
    list_only: Optional[bool] = False
    extra: Optional[str] = ""
    timeout_s: Optional[int] = 1800


class BarmanBody(BaseModel):
    host: str
    action: str                          # check|list-server|backup|list-backup|show-backup|status|delete
    server_name: str
    backup_id: Optional[str] = ""
    extra: Optional[str] = ""
    timeout_s: Optional[int] = 600


def _resolve_pg_host(token: str) -> dict:
    """Find a PG node (or haproxy/barman coord) by name/alias/host and apply defaults."""
    h = hosts_mod.find_host(token) or {
        "name": token, "alias": token, "host": token,
    }
    return hosts_mod.with_defaults(h)


@app.post("/api/pg/apply")
async def api_pg_apply(body: ApplyBody) -> dict:
    """Run a single AI-recommended DDL/maintenance statement on the leader
    (or an explicit host) and return stdout/stderr/exit_code."""
    if not body.sql or not body.sql.strip():
        return {"ok": False, "error": "empty SQL", "sql": body.sql}
    guard = _apply_guard(body.sql)
    if guard is not None:
        return {"ok": False, "error": f"apply rejected: {guard}", "sql": body.sql}
    if body.host:
        h = _resolve_host(body.host)
    else:
        from dashboard.pg_ai import _leader_node
        h = _leader_node()
    # If the statement is `CREATE INDEX …`, swap to CONCURRENTLY automatically
    # so it doesn't block writes on a Patroni leader.  Skip if the user
    # already wrote CONCURRENTLY.
    sql = body.sql.strip()
    upper = sql.upper()
    if (upper.startswith("CREATE INDEX")
            and "CONCURRENTLY" not in upper
            and "UNIQUE" not in upper.split("INDEX", 1)[1].split("ON", 1)[0]):
        sql = sql.replace("CREATE INDEX", "CREATE INDEX CONCURRENTLY", 1)
    res = await pg_client.execute_sql_async(
        h, sql, body.dbname or "postgres"
    )
    res["ok"] = res.get("exit_code", -1) == 0
    res["sql"] = sql
    res["category"] = body.category
    res["title"] = body.title
    return res


@app.post("/api/pg/reanalyze")
async def api_pg_reanalyze(body: SQLExecBody,
                           model: Optional[str] = Query(default=None)) -> dict:
    """Convenience: re-run /api/pg/explain/ai on the SAME SQL after one or
    more recommendations have been applied.  Returns the new plan +
    recommendations so the UI can show 'iteration N' of the tuning loop."""
    if body.host:
        h = _resolve_host(body.host)
    else:
        from dashboard.pg_ai import _leader_node
        h = _leader_node()
    plan = await top_act_mod.explain_analyze_async(
        h, body.dbname or "postgres", body.sql
    )
    if not plan.get("ok"):
        return {"ok": False, "error": plan.get("error", "EXPLAIN failed"),
                "plan": plan, "recommendations": []}
    chosen_model = body.model or model
    plan["_node"] = h
    recs = await top_act_mod.explain_ai_recommendations_async(
        body.sql, plan, model=chosen_model, dbname=body.dbname or "postgres",
        issue=body.issue,
    )
    recs["plan_summary"] = plan.get("summary", {})
    recs["plan"] = plan
    recs["is_reanalyze"] = True
    return recs


@app.post("/api/pg/compare")
async def api_pg_compare(body: SQLExecBody) -> dict:
    """Re-run EXPLAIN ANALYZE on the same SQL and return plan + summary so the
    UI can diff a cached BEFORE snapshot against a fresh AFTER snapshot.  This
    is purely a server-side EXPLAIN call — no LLM is invoked (the diff is
    computed client-side).  Returns the same shape as /api/pg/explain."""
    if body.host:
        h = _resolve_host(body.host)
    else:
        from dashboard.pg_ai import _leader_node
        h = _leader_node()
    plan = await top_act_mod.explain_analyze_async(
        h, body.dbname or "postgres", body.sql
    )
    plan["_node"] = h
    return plan


# ----------------------------------------------------------------------
# HAProxy / Keepalived / cluster observability
# ----------------------------------------------------------------------

@app.get("/api/pg/cluster/overview")
async def api_pg_cluster_overview() -> dict:
    """VIP ownership, port reachability, HAProxy stats CSV, log tails."""
    return await haproxy_client.cluster_overview_async()


@app.get("/api/pg/cluster/backends")
async def api_pg_cluster_backends() -> dict:
    """Return the per-backend rows parsed from the live HAProxy stats CSV."""
    raw = await asyncio.to_thread(haproxy_client._fetch_stats_csv)
    if raw.get("error"):
        return {"error": raw["error"], "backends": []}
    return {"error": None, "backends": haproxy_client.parse_backends(raw["rows"])}


@app.post("/api/pg/cluster/failover")
async def api_pg_cluster_failover(target: str = Query(default="pgnode2"),
                                  ssh_node: str = Query(default="haproxy1")) -> dict:
    """Manually promote a Patroni member to leader (for demos)."""
    return await haproxy_client.failover_async(target=target, ssh_node=ssh_node)


@app.post("/api/pg/cluster/restart_haproxy")
async def api_pg_cluster_restart_haproxy(node: str = Query(default="haproxy1")) -> dict:
    return await haproxy_client.restart_haproxy_async(node)


# ----------------------------------------------------------------------
# AI Performance tab
# ----------------------------------------------------------------------

@app.get("/api/pg/ai/perf")
async def api_pg_ai_perf(dbname: str = Query(default="postgres")) -> dict:
    """Combined performance + AI recommendation report (leader-only)."""
    return await pg_ai.full_performance_report(dbname=dbname)


@app.get("/api/pg/ai/recommendations")
async def api_pg_ai_recs(dbname: str = Query(default="postgres")) -> dict:
    """Just the rule-engine recommendations (cheap, reuses perf report)."""
    rep = await pg_ai.full_performance_report(dbname=dbname)
    return {
        "host": rep.get("host"),
        "leader": rep.get("leader"),
        "dbname": rep.get("dbname"),
        "generated_at": rep.get("generated_at"),
        "recommendations": rep.get("recommendations", []),
    }


@app.get("/api/pg/ai/big_tables")
async def api_pg_ai_big_tables(dbname: str = Query(default="postgres"),
                                limit: int = Query(default=50)) -> dict:
    leader = pg_ai._leader_node()
    return await pg_ai.big_tables_async(leader, dbname, limit=limit)


@app.get("/api/pg/ai/stale_tables")
async def api_pg_ai_stale_tables(dbname: str = Query(default="postgres"),
                                  limit: int = Query(default=50)) -> dict:
    leader = pg_ai._leader_node()
    return await pg_ai.stale_tables_async(leader, dbname, limit=limit)


@app.get("/api/pg/ai/index_usage")
async def api_pg_ai_index_usage(dbname: str = Query(default="postgres"),
                                 limit: int = Query(default=100)) -> dict:
    leader = pg_ai._leader_node()
    return await pg_ai.index_usage_async(leader, dbname, limit=limit)


@app.get("/api/pg/ai/long_running")
async def api_pg_ai_long_running(dbname: str = Query(default="postgres"),
                                  threshold_s: int = Query(default=300)) -> dict:
    leader = pg_ai._leader_node()
    return await pg_ai.long_running_async(leader, dbname, threshold_s=threshold_s)


@app.get("/api/pg/ai/blocking")
async def api_pg_ai_blocking(dbname: str = Query(default="postgres")) -> dict:
    leader = pg_ai._leader_node()
    return await pg_ai.blocking_async(leader, dbname)


@app.get("/api/pg/ai/replicas")
async def api_pg_ai_replicas(dbname: str = Query(default="postgres")) -> dict:
    leader = pg_ai._leader_node()
    return await pg_ai.replica_status_async(leader, dbname)


# ----------------------------------------------------------------------
# pgBadger-style overview endpoints (used by /pg-reports.html)
# ----------------------------------------------------------------------

@app.get("/api/pg/overview")
async def api_pg_overview(host: Optional[str] = Query(default=None),
                          dbname: str = Query(default="postgres")) -> dict:
    """Overall statistics block: counts, cache hit ratio, totals, peak conns."""
    h = _resolve_host(host)
    sql = """
        SELECT
            (SELECT count(*) FROM pg_stat_activity WHERE backend_type='client backend')         AS current_conns,
            (SELECT max(setting::int) FROM pg_settings WHERE name='max_connections')              AS max_conns,
            (SELECT sum(xact_commit + xact_rollback) FROM pg_stat_database)                      AS total_xact,
            (SELECT sum(tup_fetched + tup_returned) FROM pg_stat_database)                       AS total_rows,
            (SELECT CASE WHEN sum(blks_hit+blks_read)=0 THEN 0
                         ELSE round(100.0*sum(blks_hit)/(sum(blks_hit)+sum(blks_read)), 2) END
               FROM pg_stat_database)                                                            AS cache_hit_pct,
            (SELECT sum(temp_bytes) FROM pg_stat_database)                                       AS temp_bytes,
            (SELECT sum(conflicts) FROM pg_stat_database)                                        AS conflicts,
            (SELECT sum(deadlocks) FROM pg_stat_database)                                        AS deadlocks,
            pg_postmaster_start_time()                                                           AS uptime_since,
            current_timestamp                                                                   AS now
    """
    res = await pg_client._psql_query(h, sql, dbname=dbname, timeout=15)
    return {"host": h["host"], "dbname": dbname, "row": res[0] if res else None}


@app.get("/api/pg/connections")
async def api_pg_connections(host: Optional[str] = Query(default=None),
                             dbname: str = Query(default="postgres")) -> dict:
    """Connection distribution per db / user / client / state."""
    h = _resolve_host(host)
    by_db, by_user, by_state, by_client = await asyncio.gather(
        pg_client._psql_query(h, """
            SELECT datname, count(*) AS n
            FROM pg_stat_activity
            WHERE backend_type='client backend'
            GROUP BY datname ORDER BY n DESC LIMIT 20
        """, dbname=dbname, timeout=10),
        pg_client._psql_query(h, """
            SELECT usename, count(*) AS n
            FROM pg_stat_activity
            WHERE backend_type='client backend'
            GROUP BY usename ORDER BY n DESC LIMIT 20
        """, dbname=dbname, timeout=10),
        pg_client._psql_query(h, """
            SELECT state, count(*) AS n
            FROM pg_stat_activity
            WHERE backend_type='client backend'
            GROUP BY state ORDER BY n DESC
        """, dbname=dbname, timeout=10),
        pg_client._psql_query(h, """
            SELECT COALESCE(client_addr::text, 'local') AS client,
                   count(*) AS n
            FROM pg_stat_activity
            WHERE backend_type='client backend'
            GROUP BY 1 ORDER BY n DESC LIMIT 20
        """, dbname=dbname, timeout=10),
    )
    return {
        "host": h["host"], "dbname": dbname,
        "by_db": by_db, "by_user": by_user,
        "by_state": by_state, "by_client": by_client,
    }


@app.get("/api/pg/sessions")
async def api_pg_sessions(host: Optional[str] = Query(default=None),
                          dbname: str = Query(default="postgres")) -> dict:
    """Per-session rows: long-lived backends, age, query, state, wait."""
    h = _resolve_host(host)
    rows = await pg_client._psql_query(h, """
        SELECT pid, usename, datname, application_name, client_addr::text AS client_addr,
               state, wait_event_type, wait_event,
               EXTRACT(EPOCH FROM (now()-backend_start))::bigint  AS backend_age_s,
               EXTRACT(EPOCH FROM (now()-query_start))::bigint   AS query_age_s,
               query
        FROM pg_stat_activity
        WHERE backend_type='client backend'
        ORDER BY (query_start IS NULL), query_start DESC
        LIMIT 100
    """, dbname=dbname, timeout=10)
    return {"host": h["host"], "dbname": dbname, "sessions": rows}


@app.get("/api/pg/query_types")
async def api_pg_query_types(host: Optional[str] = Query(default=None),
                             dbname: str = Query(default="postgres")) -> dict:
    """Distribution of queries by type (select/insert/update/delete/other)."""
    h = _resolve_host(host)
    rows = await pg_client._psql_query(h, """
        SELECT
          CASE
            WHEN query ILIKE 'SELECT%'        THEN 'SELECT'
            WHEN query ILIKE 'INSERT%'        THEN 'INSERT'
            WHEN query ILIKE 'UPDATE%'        THEN 'UPDATE'
            WHEN query ILIKE 'DELETE%'        THEN 'DELETE'
            WHEN query ILIKE 'WITH%'          THEN 'WITH'
            WHEN query ILIKE 'BEGIN%' OR query ILIKE 'COMMIT%' OR query ILIKE 'END%'
                                              THEN 'TXN'
            WHEN query ILIKE 'VACUUM%' OR query ILIKE 'ANALYZE%' OR query ILIKE 'REINDEX%'
                                              THEN 'MAINT'
            WHEN query ILIKE 'EXPLAIN%'       THEN 'EXPLAIN'
            WHEN query ILIKE 'SHOW%' OR query ILIKE 'SET%'  THEN 'ADMIN'
            ELSE 'OTHER'
          END AS qtype,
          count(*) AS n
        FROM pg_stat_activity
        WHERE backend_type='client backend' AND query IS NOT NULL
        GROUP BY 1 ORDER BY n DESC
    """, dbname=dbname, timeout=10)
    return {"host": h["host"], "dbname": dbname, "types": rows}


@app.get("/api/pg/temp_files")
async def api_pg_temp_files(host: Optional[str] = Query(default=None),
                            dbname: str = Query(default="postgres")) -> dict:
    """Temp file / temp block usage per database from pg_stat_database."""
    h = _resolve_host(host)
    rows = await pg_client._psql_query(h, """
        SELECT datname,
               temp_files,
               pg_size_pretty(temp_bytes) AS temp_pretty,
               temp_bytes
        FROM pg_stat_database
        WHERE temp_files > 0
        ORDER BY temp_bytes DESC
        LIMIT 30
    """, dbname=dbname, timeout=10)
    return {"host": h["host"], "dbname": dbname, "databases": rows}


@app.get("/api/pg/database_stats")
async def api_pg_database_stats(host: Optional[str] = Query(default=None),
                                dbname: str = Query(default="postgres")) -> dict:
    """Per-database rollup from pg_stat_database — useful for the report."""
    h = _resolve_host(host)
    rows = await pg_client._psql_query(h, """
        SELECT datname,
               xact_commit, xact_rollback,
               blks_read, blks_hit,
               CASE WHEN (blks_hit+blks_read)=0 THEN 0
                    ELSE round(100.0*blks_hit/(blks_hit+blks_read), 2) END AS cache_hit_pct,
               tup_returned, tup_fetched, tup_inserted, tup_updated, tup_deleted,
               conflicts, deadlocks,
               temp_files, pg_size_pretty(temp_bytes) AS temp_pretty,
               pg_size_pretty(pg_database_size(datname)) AS size
        FROM pg_stat_database
        WHERE datname NOT IN ('template0','template1')
        ORDER BY pg_database_size(datname) DESC
    """, dbname=dbname, timeout=15)
    return {"host": h["host"], "dbname": dbname, "databases": rows}


@app.get("/api/pg/bgwriter")
async def api_pg_bgwriter(host: Optional[str] = Query(default=None),
                          dbname: str = Query(default="postgres")) -> dict:
    """Background writer + checkpointer counters from pg_stat_bgwriter / pg_stat_checkpointer / pg_stat_wal."""
    h = _resolve_host(host)
    bg, cp, wal = await asyncio.gather(
        pg_client._psql_query(h, "SELECT * FROM pg_stat_bgwriter",     dbname=dbname, timeout=10),
        pg_client._psql_query(h, "SELECT * FROM pg_stat_checkpointer", dbname=dbname, timeout=10),
        pg_client._psql_query(h, "SELECT * FROM pg_stat_wal",          dbname=dbname, timeout=10),
    )
    return {
        "host": h["host"], "dbname": dbname,
        "bgwriter": bg[0] if bg else None,
        "checkpointer": cp[0] if cp else None,
        "wal": wal[0] if wal else None,
    }


@app.get("/api/pg/replication_lag")
async def api_pg_replication_lag(host: Optional[str] = Query(default=None),
                                 dbname: str = Query(default="postgres")) -> dict:
    """Per-replica lag, sync state, LSN, and lag in seconds."""
    h = _resolve_host(host)
    rows = await pg_client._psql_query(h, """
        SELECT client_addr, state, sync_state, sync_priority,
               sent_lsn, replay_lsn,
               pg_size_pretty(pg_wal_lsn_diff(sent_lsn,  replay_lsn)) AS replay_lag_bytes,
               pg_size_pretty(pg_wal_lsn_diff(pg_current_wal_lsn(), replay_lsn)) AS apply_lag_bytes,
               EXTRACT(EPOCH FROM (now() - replay_lsn_time))::bigint AS replay_lag_s,
               EXTRACT(EPOCH FROM (now() - backend_start))::bigint    AS connected_for_s
        FROM pg_stat_replication
    """, dbname=dbname, timeout=10)
    return {"host": h["host"], "dbname": dbname, "replicas": rows}


@app.get("/api/pg/error_events")
async def api_pg_error_events(host: Optional[str] = Query(default=None),
                              dbname: str = Query(default="postgres")) -> dict:
    """Error summary derived from the PostgreSQL log tail."""
    h = _resolve_host(host)
    # Use bash -c to defer the glob expansion until we're root (sudo), otherwise the
    # non-privileged shell expands the glob before sudo and finds nothing.
    log = await ssh_run(
        h["host"], "PG_LOG=$(sudo -n bash -c 'ls -1t /var/lib/pgsql/*/data/log/postgresql-*.log /var/log/postgresql/postgresql-*.log 2>/dev/null' | head -1); "
                   "if [ -n \"$PG_LOG\" ]; then echo \"$PG_LOG\"; "
                   "  sudo -n tail -n 2000 \"$PG_LOG\" 2>/dev/null; fi",
        h["user"], h["port"], h["key"], timeout=20,
    )
    lines = (log["stdout"] or "").splitlines()
    path = lines[0] if lines else ""
    body = "\n".join(lines[1:]) if len(lines) > 1 else ""
    counts = {"PANIC": 0, "FATAL": 0, "ERROR": 0, "WARNING": 0, "LOG": 0, "other": 0}
    examples = {"PANIC": [], "FATAL": [], "ERROR": [], "WARNING": []}
    import re as _re
    rx = _re.compile(r"\b(PANIC|FATAL|ERROR|WARNING|LOG):\s*(.*)")
    for line in body.splitlines():
        m = rx.search(line)
        if not m:
            continue
        level, msg = m.group(1), m.group(2)
        counts[level] = counts.get(level, 0) + 1
        if level in examples and len(examples[level]) < 5:
            examples[level].append(msg[:240])
    return {"host": h["host"], "dbname": dbname, "path": path,
            "counts": counts, "examples": examples}


# ----------------------------------------------------------------------
# pgBadger-Style Reports
# ----------------------------------------------------------------------

@app.get("/api/pgbadger/overview")
async def api_pgbadger_overview(host: Optional[str] = Query(default=None),
                                 dbname: str = Query(default="postgres")) -> dict:
    """Generate overview statistics similar to pgBadger's general section."""
    h = _resolve_host(host)
    return await pgbadger_reports.get_overview_async(h, dbname)


@app.get("/api/pgbadger/slowest_queries")
async def api_pgbadger_slowest(host: Optional[str] = Query(default=None),
                                dbname: str = Query(default="postgres"),
                                limit: int = Query(default=20)) -> dict:
    """Get slowest queries from pg_stat_statements or pg_stat_activity."""
    h = _resolve_host(host)
    return await pgbadger_reports.get_slowest_queries_async(h, dbname, limit)


@app.get("/api/pgbadger/frequent_queries")
async def api_pgbadger_frequent(host: Optional[str] = Query(default=None),
                                 dbname: str = Query(default="postgres"),
                                 limit: int = Query(default=20)) -> dict:
    """Get most frequently executed queries."""
    h = _resolve_host(host)
    return await pgbadger_reports.get_most_frequent_queries_async(h, dbname, limit)


@app.get("/api/pgbadger/io_queries")
async def api_pgbadger_io(host: Optional[str] = Query(default=None),
                           dbname: str = Query(default="postgres"),
                           limit: int = Query(default=20)) -> dict:
    """Get queries with highest I/O load."""
    h = _resolve_host(host)
    return await pgbadger_reports.get_highest_load_queries_async(h, dbname, limit)


@app.get("/api/pgbadger/connections")
async def api_pgbadger_connections(host: Optional[str] = Query(default=None),
                                    dbname: str = Query(default="postgres")) -> dict:
    """Get detailed connection statistics."""
    h = _resolve_host(host)
    return await pgbadger_reports.get_connection_stats_async(h, dbname)


@app.get("/api/pgbadger/locks")
async def api_pgbadger_locks(host: Optional[str] = Query(default=None),
                              dbname: str = Query(default="postgres")) -> dict:
    """Get lock analysis including blocking sessions."""
    h = _resolve_host(host)
    return await pgbadger_reports.get_lock_analysis_async(h, dbname)


@app.get("/api/pgbadger/tables")
async def api_pgbadger_tables(host: Optional[str] = Query(default=None),
                               dbname: str = Query(default="postgres"),
                               limit: int = Query(default=50)) -> dict:
    """Get table statistics including scans, reads, writes."""
    h = _resolve_host(host)
    return await pgbadger_reports.get_table_stats_async(h, dbname, limit)


@app.get("/api/pgbadger/indexes")
async def api_pgbadger_indexes(host: Optional[str] = Query(default=None),
                                dbname: str = Query(default="postgres"),
                                limit: int = Query(default=50)) -> dict:
    """Get index usage statistics."""
    h = _resolve_host(host)
    return await pgbadger_reports.get_index_stats_async(h, dbname, limit)


@app.get("/api/pgbadger/maintenance")
async def api_pgbadger_maintenance(host: Optional[str] = Query(default=None),
                                    dbname: str = Query(default="postgres")) -> dict:
    """Get vacuum, analyze, checkpoint, and WAL statistics."""
    h = _resolve_host(host)
    return await pgbadger_reports.get_maintenance_stats_async(h, dbname)


@app.get("/api/pgbadger/replication")
async def api_pgbadger_replication(host: Optional[str] = Query(default=None),
                                    dbname: str = Query(default="postgres")) -> dict:
    """Get replication status and lag statistics."""
    h = _resolve_host(host)
    return await pgbadger_reports.get_replication_stats_async(h, dbname)


@app.get("/api/pgbadger/full_report")
async def api_pgbadger_full(host: Optional[str] = Query(default=None),
                             dbname: str = Query(default="postgres")) -> dict:
    """Generate complete pgBadger-style report."""
    h = _resolve_host(host)
    return await pgbadger_reports.generate_full_report_async(h, dbname)


# ----------------------------------------------------------------------
# Extended pgBadger reports — covers the full README inventory
# ----------------------------------------------------------------------

@app.get("/api/pgbadger/top_queries")
async def api_pgbadger_top_queries(host: Optional[str] = Query(default=None),
                                   dbname: str = Query(default="postgres"),
                                   limit: int = Query(default=20)) -> dict:
    h = _resolve_host(host)
    return await pgbadger_reports.get_top_queries_async(h, dbname, limit)


@app.get("/api/pgbadger/wait_queries")
async def api_pgbadger_wait_queries(host: Optional[str] = Query(default=None),
                                    dbname: str = Query(default="postgres")) -> dict:
    h = _resolve_host(host)
    return await pgbadger_reports.get_wait_queries_async(h, dbname)


@app.get("/api/pgbadger/histograms")
async def api_pgbadger_histograms(host: Optional[str] = Query(default=None),
                                  dbname: str = Query(default="postgres")) -> dict:
    h = _resolve_host(host)
    return await pgbadger_reports.get_query_histograms_async(h, dbname)


@app.get("/api/pgbadger/top_errors")
async def api_pgbadger_top_errors(host: Optional[str] = Query(default=None),
                                  dbname: str = Query(default="postgres"),
                                  limit: int = Query(default=20)) -> dict:
    h = _resolve_host(host)
    return await pgbadger_reports.get_top_errors_async(h, dbname, limit)


@app.get("/api/pgbadger/workload")
async def api_pgbadger_workload(host: Optional[str] = Query(default=None),
                                dbname: str = Query(default="postgres")) -> dict:
    h = _resolve_host(host)
    return await pgbadger_reports.get_workload_distribution_async(h, dbname)


@app.get("/api/pgbadger/hourly")
async def api_pgbadger_hourly(host: Optional[str] = Query(default=None),
                              dbname: str = Query(default="postgres")) -> dict:
    h = _resolve_host(host)
    return await pgbadger_reports.get_hourly_timeseries_async(h, dbname)


@app.get("/api/pgbadger/pgbouncer")
async def api_pgbadger_pgbouncer() -> dict:
    return await pgbadger_reports.get_pgbouncer_overview_async()


# ----------------------------------------------------------------------
# Chatbot (Ollama-backed, dashboard tools)
# ----------------------------------------------------------------------

class ChatBody(BaseModel):
    message: str
    model: Optional[str] = None
    history: Optional[list[dict]] = None


@app.get("/api/chat/models")
async def api_chat_models() -> dict:
    """List the local ollama models that the chat UI can pick from."""
    models = await chatbot.get_agent().list_models()
    return {"models": models, "default": chatbot.DEFAULT_MODEL}


@app.get("/api/chat/tools")
async def api_chat_tools() -> dict:
    """Debug: list the tool catalog exposed to the LLM."""
    return {"tools": [t["function"]["name"] for t in chatbot.TOOL_CATALOG]}


@app.post("/api/chat")
async def api_chat(body: ChatBody) -> dict:
    """Single-turn chat (the frontend holds the history)."""
    if not body.message.strip():
        raise HTTPException(status_code=400, detail="message is required")
    agent = chatbot.get_agent(model=body.model) if body.model else chatbot.get_agent()
    result = await agent.run(body.message, history=body.history or [])
    return result


@app.post("/chatbot/ask")
async def chatbot_ask_alias(body: ChatBody) -> dict:
    """Backwards-compat alias used by older chat widgets.  Mirrors /api/chat."""
    return await api_chat(body)


# ---- pg_collector (AWS Labs script) ----

@app.get("/api/pg/collector/sections")
async def api_pg_collector_sections() -> dict:
    """List all sections extracted from pg_collector.sql."""
    secs = await pg_collector_mod.list_sections()
    return {"ok": True, "n_sections": len(secs), "sections": secs}


@app.get("/api/pg/collector/run")
async def api_pg_collector_run(
    host: str = Query(...),
    section: str = Query(...),
    dbname: str = Query("postgres"),
    statement: int = Query(0),
    schema: str = Query(""),
) -> dict:
    """Run one statement of one section on `host`/`dbname`.

    When `schema` is non-empty we apply a `SET search_path TO <schema>` plus
    qualifying any unqualified table names in the pg_collector statement.
    pg_collector queries are all written as `select … from public.<tbl> …`
    or fully catalog-qualified, so a `SET search_path` is enough to make
    table/Access_Profile/etc. queries pick up the requested schema.
    """
    return await pg_collector_mod.run_section(
        host, section, dbname, statement, schema=schema or None,
    )


@app.get("/api/pg/collector/analyze")
async def api_pg_collector_analyze(
    host: str = Query(...),
    dbname: str = Query("postgres"),
    schema: str = Query(""),
    model: str = Query(""),
) -> dict:
    """Run every pg_collector section and ask Ollama for a single risk report.

    Returns a JSON shape with:
        - summary      : 2-4 sentence executive summary
        - findings     : [{level, title, detail, section}, ...]  (crit / warn / ok)
        - suggestions  : [{title, detail, command}, ...]  improvement actions
        - sections     : per-section status (id, label, ok, row_count, error)
    """
    return await pg_collector_mod.analyze_all_sections(
        host, dbname, schema=schema or None, model=model or None,
    )


if __name__ == "__main__":
    import uvicorn
    uvicorn.run("dashboard.app:app", host="0.0.0.0", port=8090, reload=False)


# ---------------------------------------------------------------------------
# Backup & Recovery endpoints
# ---------------------------------------------------------------------------

@app.get("/api/pg/backup/tools")
async def api_pg_backup_tools(host: str = Query(...)) -> dict:
    """Return which backup tools are installed on the requested host."""
    node = _resolve_pg_host(host)
    return await backup_mod.detect_tools_async(node)


@app.post("/api/pg/backup/basebackup")
async def api_pg_backup_basebackup(body: BaseBackupBody) -> dict:
    node = _resolve_pg_host(body.host)
    return await backup_mod.run_pg_basebackup_async(
        node,
        target=body.target or "",
        label=body.label or "dashboard_basebackup",
        compress=bool(body.compress),
        checkpoint=body.checkpoint or "fast",
        wal_method=body.wal_method or "stream",
        rate_mbps=int(body.rate_mbps or 0),
        progress=bool(body.progress),
        timeout_s=int(body.timeout_s or 1800),
    )


@app.post("/api/pg/backup/dump")
async def api_pg_backup_dump(body: DumpBody) -> dict:
    node = _resolve_pg_host(body.host)
    return await backup_mod.run_pg_dump_async(
        node,
        dbname=body.dbname,
        schemas=body.schemas or None,
        tables=body.tables or None,
        exclude_schemas=body.exclude_schemas or None,
        exclude_tables=body.exclude_tables or None,
        format=body.format or "custom",
        output_file=body.output_file or "",
        output_dir=body.output_dir or "",
        compress=int(body.compress or 0),
        data_only=bool(body.data_only),
        schema_only=bool(body.schema_only),
        no_owner=bool(body.no_owner),
        no_privileges=bool(body.no_privileges),
        create=bool(body.create),
        clean=bool(body.clean),
        insert_columns=bool(body.insert_columns),
        jobs=int(body.jobs or 0),
        extra=body.extra or "",
        timeout_s=int(body.timeout_s or 1800),
    )


@app.post("/api/pg/backup/restore")
async def api_pg_backup_restore(body: RestoreBody) -> dict:
    node = _resolve_pg_host(body.host)
    return await backup_mod.run_pg_restore_async(
        node,
        input_path=body.input_path,
        target_db=body.target_db or "",
        dbname=body.dbname or "",
        format=body.format or "auto",
        clean=bool(body.clean),
        create=bool(body.create),
        no_owner=bool(body.no_owner),
        no_privileges=bool(body.no_privileges),
        data_only=bool(body.data_only),
        schema_only=bool(body.schema_only),
        jobs=int(body.jobs or 0),
        list_only=bool(body.list_only),
        extra=body.extra or "",
        timeout_s=int(body.timeout_s or 1800),
    )


@app.post("/api/pg/backup/barman")
async def api_pg_backup_barman(body: BarmanBody) -> dict:
    node = _resolve_pg_host(body.host)
    return await backup_mod.run_barman_async(
        node,
        action=body.action,
        server_name=body.server_name,
        backup_id=body.backup_id or "",
        extra=body.extra or "",
        timeout_s=int(body.timeout_s or 600),
    )


@app.get("/api/pg/backup/inventory")
async def api_pg_backup_inventory(host: str = Query(...),
                                 path: str = Query("")) -> dict:
    """List existing backup files on the remote node."""
    node = _resolve_pg_host(host)
    return await backup_mod.list_backups_async(
        node, path=path or backup_mod.PG_BACKUP_DIR,
    )


@app.get("/api/pg/backup/reports")
async def api_pg_backup_reports(tools: str = Query(""),
                                path: str = Query("")) -> dict:
    """Cluster-wide backup inventory: walk every pgnode's backup directory
    and return structured records grouped by host.  Optional `tools`
    filter accepts a comma-separated list (`pg_basebackup,pg_dump`,
    ...) to restrict the report to a subset of tools."""
    tool_list = [t.strip() for t in tools.split(",") if t.strip()] or None
    return await backup_mod.reports_cluster_async(
        tools=tool_list, path=path or backup_mod.PG_BACKUP_DIR,
    )


@app.get("/api/pg/backup/file")
async def api_pg_backup_file(host: str = Query(...),
                             path: str = Query(...)) -> dict:
    """Fetch a single backup artefact from the remote node, base64-encoded."""
    node = _resolve_pg_host(host)
    return await backup_mod.fetch_backup_file_async(node, path)


@app.get("/api/pg/backup/databases")
async def api_pg_backup_databases(host: str = Query(...)) -> dict:
    """List databases on the target host (used to populate the form dropdowns)."""
    node = _resolve_pg_host(host)
    dbs = await pg_client.list_databases_async(node)
    return {"host": host, "databases": dbs}


@app.get("/api/pg/backup/schemas")
async def api_pg_backup_schemas(host: str = Query(...),
                                dbname: str = Query("postgres")) -> dict:
    node = _resolve_pg_host(host)
    schemas = await pg_client.list_schemas_async(node, dbname=dbname or "postgres")
    return {"host": host, "dbname": dbname, "schemas": schemas}


@app.get("/api/pg/backup/tables")
async def api_pg_backup_tables(host: str = Query(...),
                               dbname: str = Query("postgres"),
                               schema: str = Query("")) -> dict:
    node = _resolve_pg_host(host)
    tables = await pg_client.list_tables_async(node, dbname=dbname or "postgres",
                                               schema=schema or None)
    return {"host": host, "dbname": dbname, "schema": schema, "tables": tables}
