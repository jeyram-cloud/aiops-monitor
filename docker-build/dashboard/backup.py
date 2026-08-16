"""PostgreSQL backup & recovery helpers.

Wraps the standard PostgreSQL backup tools (pg_basebackup, pg_dump,
pg_restore) and the third-party Barman CLI when installed.  All calls
are routed through SSH (paramiko) so we never need a direct TCP route
to the pgnodes.

Design notes:
  * pg_basebackup must be run as the postgres OS user (or via sudo)
    because it needs read access to PGDATA.  We always invoke it via
    `sudo -n -u postgres` to keep parity with `_psql_query`.
  * pg_dump/pg_restore may run on any reachable host — they take a
    `-h` argument.  By default we run them on the Patroni leader
    because that is where the user is most likely editing data.
  * Barman is a separate coordinator process and lives on its own
    host (typically haproxy1 or a dedicated backup host).  The user
    picks the Barman host in the form.  When barman is not installed
    on that host the endpoint reports `installed: false` and the UI
    can offer an install hint.
"""
from __future__ import annotations

import asyncio
import base64
import datetime
import json
import os
import re
import shlex
import time
from typing import Optional

from dashboard.ssh_client import ssh_run, PRIVATE_KEY
from dashboard.pg_client import (_psql_env, list_databases_async, list_schemas_async,
                                   PG_SOCKET_DIR, PG_PASSWORD, PG_PORT)
from dashboard import hosts as hosts_mod


def _key(node: dict) -> str:
    k = node.get("key")
    return k or PRIVATE_KEY


# Where to write backup artefacts on the pgnode.  Patroni runs as the
# postgres OS user so the dir must be owned by postgres.
PG_BACKUP_DIR = "/var/lib/pgsql/backups"

# Default format selection for pg_dump/pg_restore.  `custom` is the
# most flexible (compressed, supports --table/--schema re-ordering).
PG_DUMP_FORMATS = ("plain", "custom", "directory", "tar")
PG_RESTORE_FORMATS = ("custom", "plain", "directory", "tar")


# ---------------------------------------------------------------------------
# Tooling detection
# ---------------------------------------------------------------------------

async def detect_tools_async(node: dict) -> dict:
    """Return which backup tools are installed on `node` (with version)."""
    cmd = (
        "for t in pg_basebackup pg_dump pg_restore barman restic pgbackrest wal-g; do "
        "  p=$(command -v \"$t\" 2>/dev/null); "
        "  if [ -n \"$p\" ]; then v=$($t --version 2>&1 | head -1); "
        "    echo \"$t|$p|$v\"; "
        "  fi; "
        "done"
    )
    res = await ssh_run(node["host"], cmd, node.get("user", "vagrant"),
                        node.get("port", 22), _key(node), timeout=20)
    tools = {}
    for line in (res.get("stdout") or "").splitlines():
        line = line.strip()
        if not line or "|" not in line:
            continue
        name, path, ver = (line.split("|", 2) + ["", "", ""])[:3]
        tools[name] = {"installed": True, "path": path, "version": ver}
    # All requested tools, with installed=False if not found
    for t in ("pg_basebackup", "pg_dump", "pg_restore", "barman",
              "restic", "pgbackrest", "wal-g"):
        tools.setdefault(t, {"installed": False, "path": "", "version": ""})
    return {
        "host": node["host"],
        "name": node.get("name", ""),
        "tools": tools,
    }


# ---------------------------------------------------------------------------
# pg_basebackup
# ---------------------------------------------------------------------------

async def run_pg_basebackup_async(node: dict, *, target: str = "",
                                  label: str = "dashboard_basebackup",
                                  xlog: bool = True,
                                  compress: bool = False,
                                  checkpoint: str = "fast",
                                  wal_method: str = "stream",
                                  rate_mbps: int = 0,
                                  progress: bool = False,
                                  timeout_s: int = 1800) -> dict:
    """Run `pg_basebackup` on the target node.  Always as the postgres user
    so we can read PGDATA.  Output goes into `target` (a directory on the
    remote node, defaults to /var/lib/pgsql/backups/<label>_<ts>).

    Parameters
    ----------
    node       : hosts_mod host dict (the SSH target)
    target     : output directory on the remote node; auto-generated if blank
    label      : --label value, also used to build the auto target path
    xlog       : deprecated in PG15+, kept for backwards compat
    compress   : --gzip/-z
    wal_method : 'stream' (default), 'fetch', or 'none'
    rate_mbps  : --max-rate cap in MB/s (0 = no cap)
    progress   : --progress, prints a progress report in the response
    """
    ts = time.strftime("%Y%m%d_%H%M%S")
    if not target:
        target = f"{PG_BACKUP_DIR}/basebackup_{label}_{ts}.tar"
    # pg_basebackup's -z (gzip) only works in tar output mode (-Ft).  We
    # therefore always run in tar mode: if the user didn't pick a .tar
    # suffix we silently change the target to one.  This is the safest
    # behaviour because plain-dir mode with -z raises "only tar mode
    # backups can be compressed" (the user hit this in the screenshot).
    target_is_tar = target.endswith(".tar")
    tar_forced = False
    if not target_is_tar:
        # Force tar suffix so -z is legal.  The dir on disk will actually
        # be the filename the user gave (a tar archive file).
        target = target + ("" if target.endswith("/") else "") + ".tar"
        target_is_tar = True
        tar_forced = True
    use_compress = bool(compress)  # always legal now
    # Decide the WAL method.  pg_basebackup in PG 15+ rejects " -X none"
    # (a single space-padded flag) and only accepts "none" as a single
    # word.  Normalize to whichever form matches the user's choice.
    if wal_method not in ("stream", "fetch", "none"):
        wal_method = "stream"
    # All options before the D (which must be last before the target dir).
    # pg_basebackup must connect as a user that has pg_hba replication
    # privileges.  The Patroni-managed pg_hba.conf only allows
    # `replication` for the `replicator` user over 127.0.0.1 (no row for
    # the postgres superuser, and no `local replication` line either —
    # so a Unix-socket connection as postgres is rejected by HBA).  We
    # therefore always use `-U replicator` and route through TCP
    # (`-h 127.0.0.1`) which is covered by the `host replication all`
    # pg_hba row we added.  The replicator password is supplied via env.
    args = ["-Ft", "-D", target, "-l", label,
            "-h", "127.0.0.1", "-U", "replicator",
            "-c", "fast" if checkpoint == "fast" else "spread"]
    if progress:
        args += ["-P"]
    # The -X flag is mutually exclusive with -P/-Ft etc; set it explicitly.
    args += ["-X", wal_method]
    if wal_method == "stream":
        args += ["-S", f"slot_{label}"]
    if use_compress:
        args += ["-z"]
    if rate_mbps and rate_mbps > 0:
        args += ["--max-rate", f"{rate_mbps}M"]
    # Replication-only: pg_basebackup needs the REPLICATION_PASSWORD (for the
    # `replicator` user), not PG_PASSWORD (which is the superuser's).  We
    # build a small env prefix that points psql/pg_basebackup at TCP and
    # supplies the correct password — Patroni's pg_hba only allows
    # `replication` connections for `replicator`, never for `postgres`.
    repl_env = (
        f"PGHOST={shlex.quote('127.0.0.1')} "
        f"PGPORT={PG_PORT} "
        f"PGUSER=replicator "
        f"PGPASSWORD={shlex.quote(os.getenv('REPLICATION_PASSWORD', 'Replicator@123'))} "
    )
    use_slot = wal_method == "stream"
    slot_name = f"slot_{label}" if use_slot else ""

    # PG16 requires the physical replication slot to exist before
    # `pg_basebackup -X stream -S <name>` is invoked, otherwise the
    # command fails with "replication slot ... does not exist".  Pre-
    # create it as the postgres superuser (over the Unix socket which is
    # covered by `local all all trust`).  We always try to drop the slot
    # afterwards so retries don't collide.
    slot_setup = ""
    if use_slot:
        slot_setup = (
            f"sudo -n -u postgres PGPASSWORD={shlex.quote(PG_PASSWORD)} "
            f"PGHOST={shlex.quote(PG_SOCKET_DIR)} PGUSER=postgres "
            f"psql -d postgres -tAc "
            f"\"SELECT 'create ' || CASE WHEN EXISTS(SELECT 1 FROM "
            f"pg_replication_slots WHERE slot_name='{slot_name}') "
            f"THEN '' ELSE pg_create_physical_replication_slot('{slot_name}')::text END;\" "
            f"2>/dev/null; "
        )

    cmd = (
        f"sudo -n -u postgres {repl_env} "
        f"pg_basebackup " + " ".join(shlex.quote(a) for a in args)
    )
    full_cmd = slot_setup + cmd
    res = await ssh_run(node["host"], full_cmd, node.get("user", "vagrant"),
                        node.get("port", 22), _key(node),
                        timeout=timeout_s)

    # Best-effort cleanup of the slot we created (so the next run with
    # the same label starts fresh).
    if use_slot and res.get("exit_code", -1) == 0:
        cleanup = (
            f"sudo -n -u postgres PGPASSWORD={shlex.quote(PG_PASSWORD)} "
            f"PGHOST={shlex.quote(PG_SOCKET_DIR)} PGUSER=postgres "
            f"psql -d postgres -tAc "
            f"\"SELECT pg_drop_replication_slot('{slot_name}');\" 2>/dev/null; "
        )
        await ssh_run(node["host"], cleanup, node.get("user", "vagrant"),
                      node.get("port", 22), _key(node), timeout=10)
    return {
        "host": node["host"],
        "name": node.get("name", ""),
        "tool": "pg_basebackup",
        "target": target,
        "command": "pg_basebackup " + " ".join(args),
        "compressed": use_compress,
        "compress_requested": bool(compress),
        "tar_forced": tar_forced,
        "stdout": res.get("stdout", ""),
        "stderr": res.get("stderr", ""),
        "exit_code": res.get("exit_code", -1),
        "ok": res.get("exit_code", -1) == 0,
    }


# ---------------------------------------------------------------------------
# pg_dump / pg_restore
# ---------------------------------------------------------------------------

async def run_pg_dump_async(node: dict, *, dbname: str,
                            schemas: list[str] | None = None,
                            tables: list[str] | None = None,
                            exclude_schemas: list[str] | None = None,
                            exclude_tables: list[str] | None = None,
                            format: str = "custom",
                            output_dir: str = "",
                            output_file: str = "",
                            compress: int = 0,
                            data_only: bool = False,
                            schema_only: bool = False,
                            no_owner: bool = False,
                            no_privileges: bool = False,
                            create: bool = False,
                            clean: bool = False,
                            insert_columns: bool = False,
                            jobs: int = 0,
                            extra: str = "",
                            timeout_s: int = 1800) -> dict:
    """Run `pg_dump` on the target node.  Always as the postgres user.

    Output naming: when format is 'directory' the path must be a dir,
    otherwise a file with the appropriate extension.
    """
    dbname = dbname or "postgres"
    if format not in PG_DUMP_FORMATS:
        return {"ok": False, "error": f"unsupported format: {format}",
                "tool": "pg_dump", "host": node["host"]}
    ts = time.strftime("%Y%m%d_%H%M%S")
    ext = {"plain": "sql", "custom": "dump", "directory": "dir",
           "tar": "tar"}[format]
    if not output_file and format != "directory":
        output_file = f"{PG_BACKUP_DIR}/pgdump_{dbname}_{ts}.{ext}"
    if not output_dir and format == "directory":
        output_dir = f"{PG_BACKUP_DIR}/pgdump_{dbname}_{ts}.dir"
    target = output_dir if format == "directory" else output_file

    args = ["-d", dbname, "-h", "localhost", "-U", "postgres", "-F", format]
    if format != "plain" and compress:
        args += ["-Z", str(compress)]
    if format == "directory" and jobs > 1:
        args += ["-j", str(jobs)]
    if data_only:
        args.append("--data-only")
    if schema_only:
        args.append("--schema-only")
    if no_owner:
        args.append("--no-owner")
    if no_privileges:
        args.append("--no-privileges")
    if create:
        args.append("--create")
    if clean:
        args.append("--clean")
    if insert_columns:
        args.append("--inserts")  # column names in every INSERT
    for s in (schemas or []):
        args += ["--schema", s]
    for t in (tables or []):
        args += ["--table", t]
    for s in (exclude_schemas or []):
        args += ["--exclude-schema", s]
    for t in (exclude_tables or []):
        args += ["--exclude-table", t]
    if extra:
        # Caller can pass extra shell-safe args (split on whitespace).
        args += shlex.split(extra)
    args += ["-f", target]

    # Ensure backup dir exists and is writable by postgres.
    mkdir = f"sudo -n -u postgres mkdir -p {shlex.quote(os.path.dirname(target) or PG_BACKUP_DIR)}; "
    cmd = mkdir + (
        f"sudo -n -u postgres {_psql_env()} "
        f"pg_dump " + " ".join(shlex.quote(a) for a in args)
    )
    res = await ssh_run(node["host"], cmd, node.get("user", "vagrant"),
                        node.get("port", 22), _key(node),
                        timeout=timeout_s)
    return {
        "host": node["host"],
        "name": node.get("name", ""),
        "tool": "pg_dump",
        "dbname": dbname,
        "format": format,
        "target": target,
        "command": "pg_dump " + " ".join(args),
        "stdout": res.get("stdout", ""),
        "stderr": res.get("stderr", ""),
        "exit_code": res.get("exit_code", -1),
        "ok": res.get("exit_code", -1) == 0,
    }


async def run_pg_restore_async(node: dict, *, input_path: str,
                               dbname: str = "",
                               target_db: str = "",
                               format: str = "auto",
                               clean: bool = False,
                               create: bool = False,
                               no_owner: bool = False,
                               no_privileges: bool = False,
                               data_only: bool = False,
                               schema_only: bool = False,
                               jobs: int = 0,
                               list_only: bool = False,
                               extra: str = "",
                               timeout_s: int = 1800) -> dict:
    """Run `pg_restore` on the target node.  If `target_db` is empty the
    restore uses the database name stored in the dump (`--create` makes
    pg_restore CREATE the DB as needed)."""
    if not input_path:
        return {"ok": False, "error": "input_path is required",
                "tool": "pg_restore", "host": node["host"]}
    args = ["-h", "localhost", "-U", "postgres"]
    if format and format != "auto":
        args += ["-F", format]
    if target_db:
        args += ["-d", target_db]
    elif dbname:
        args += ["-d", dbname]
    if clean:
        args.append("--clean")
    if create:
        args.append("--create")
    if no_owner:
        args.append("--no-owner")
    if no_privileges:
        args.append("--no-privileges")
    if data_only:
        args.append("--data-only")
    if schema_only:
        args.append("--schema-only")
    if list_only:
        args.append("--list")
    if jobs > 1:
        args += ["-j", str(jobs)]
    if extra:
        args += shlex.split(extra)
    args.append(input_path)
    cmd = (
        f"sudo -n -u postgres {_psql_env()} "
        f"pg_restore " + " ".join(shlex.quote(a) for a in args)
    )
    res = await ssh_run(node["host"], cmd, node.get("user", "vagrant"),
                        node.get("port", 22), _key(node),
                        timeout=timeout_s)
    return {
        "host": node["host"],
        "name": node.get("name", ""),
        "tool": "pg_restore",
        "target_db": target_db or dbname,
        "input_path": input_path,
        "command": "pg_restore " + " ".join(args),
        "stdout": res.get("stdout", ""),
        "stderr": res.get("stderr", ""),
        "exit_code": res.get("exit_code", -1),
        "ok": res.get("exit_code", -1) == 0,
    }


# ---------------------------------------------------------------------------
# Barman
# ---------------------------------------------------------------------------

async def run_barman_async(node: dict, *, action: str,
                           server_name: str = "",
                           backup_id: str = "",
                           extra: str = "",
                           timeout_s: int = 600) -> dict:
    """Run `barman` (or `barman-cli`) on the Barman coordinator host.

    Supported actions: check, list-server, backup, restore, list-backup,
    show-backup, status, switch-xlog, cron, delete, rebuild-xlogdb.
    """
    args = []
    if not server_name:
        return {"ok": False, "error": "server_name is required for barman",
                "tool": "barman", "host": node["host"]}
    if action == "check":
        args = ["check", server_name]
    elif action == "list-server":
        args = ["list-server"]
    elif action == "backup":
        args = ["backup", server_name]
    elif action == "list-backup":
        args = ["list-backup", server_name]
    elif action == "show-backup":
        if not backup_id:
            return {"ok": False, "error": "backup_id is required for show-backup",
                    "tool": "barman", "host": node["host"]}
        args = ["show-backup", server_name, backup_id]
    elif action == "status":
        args = ["status", server_name]
    elif action == "delete":
        if not backup_id:
            return {"ok": False, "error": "backup_id is required for delete",
                    "tool": "barman", "host": node["host"]}
        args = ["delete", server_name, backup_id]
    else:
        return {"ok": False, "error": f"unsupported barman action: {action}",
                "tool": "barman", "host": node["host"]}
    if extra:
        args += shlex.split(extra)
    cmd = "barman " + " ".join(shlex.quote(a) for a in args)
    res = await ssh_run(node["host"], cmd, node.get("user", "vagrant"),
                        node.get("port", 22), _key(node),
                        timeout=timeout_s)
    # barman CLI is installed via `barman` package; the wrapper command
    # is just `barman`.  If absent the shell error will be in stderr.
    installed = "command -v barman >/dev/null"
    detect = await ssh_run(node["host"], f"command -v barman && echo INSTALLED || echo MISSING",
                           node.get("user", "vagrant"),
                           node.get("port", 22), _key(node), timeout=10)
    return {
        "host": node["host"],
        "name": node.get("name", ""),
        "tool": "barman",
        "action": action,
        "server_name": server_name,
        "backup_id": backup_id,
        "barman_installed": "INSTALLED" in (detect.get("stdout") or ""),
        "command": cmd,
        "stdout": res.get("stdout", ""),
        "stderr": res.get("stderr", ""),
        "exit_code": res.get("exit_code", -1),
        "ok": (res.get("exit_code", -1) == 0
               and "INSTALLED" in (detect.get("stdout") or "")),
    }


# ---------------------------------------------------------------------------
# Backup inventory (list existing backups on a node)
# ---------------------------------------------------------------------------

async def list_backups_async(node: dict, path: str = PG_BACKUP_DIR) -> dict:
    """List files under the backup directory on the remote node."""
    cmd = (
        f"ls -lht {shlex.quote(path)} 2>/dev/null | head -50; "
        f"echo '---SIZE---'; du -sh {shlex.quote(path)} 2>/dev/null"
    )
    res = await ssh_run(node["host"], cmd, node.get("user", "vagrant"),
                        node.get("port", 22), _key(node), timeout=20)
    return {
        "host": node["host"],
        "name": node.get("name", ""),
        "path": path,
        "stdout": res.get("stdout", ""),
        "stderr": res.get("stderr", ""),
        "exit_code": res.get("exit_code", -1),
    }


# ---------------------------------------------------------------------------
# Backup reports (structured inventory + cluster-wide rollup)
# ---------------------------------------------------------------------------

import re
import time as _time
from datetime import datetime


# Heuristic filename classifier — turns `pgdump_postgres_20260614_213122.dump`
# into a structured {tool, db, kind, ts} record.  Anything we can't parse
# is still returned under the "file" bucket so the UI can render it.
_TOOL_PATTERNS = [
    (re.compile(r"^basebackup_(?P<label>[^_]+)_\d{8}_\d{6}\.tar$"),
     "pg_basebackup"),
    (re.compile(r"^pgdump_(?P<db>[^_]+)_\d{8}_\d{6}\.dump$"),
     "pg_dump"),
    (re.compile(r"^pgdump_(?P<db>[^_]+)_\d{8}_\d{6}\.sql$"),
     "pg_dump"),
    (re.compile(r"^pgdump_(?P<db>[^_]+)_\d{8}_\d{6}\.tar$"),
     "pg_dump"),
    (re.compile(r"^pgdump_(?P<db>[^_]+)_\d{8}_\d{6}\.dir$"),
     "pg_dump"),
    (re.compile(r"^pg_dump_test.*\.(dump|sql|tar)$"),
     "pg_dump"),
]
_TS_RE = re.compile(r"_(\d{8})_(\d{6})\.")


def _classify(filename: str) -> dict:
    """Identify which tool produced this backup file and when."""
    base = filename.rstrip("/")
    if base.endswith(".tar") and "basebackup" in base:
        tool = "pg_basebackup"
    elif base.endswith((".dump", ".sql", ".tar", ".dir")) and "pgdump" in base:
        tool = "pg_dump"
    elif "pg_dump" in base:
        tool = "pg_dump"
    elif "basebackup" in base:
        tool = "pg_basebackup"
    else:
        tool = "unknown"
    m = _TS_RE.search(base)
    ts_iso = ""
    if m:
        try:
            ts_iso = datetime.strptime(m.group(1) + m.group(2),
                                       "%Y%m%d%H%M%S").isoformat()
        except ValueError:
            ts_iso = ""
    return {"tool": tool, "ts": ts_iso, "filename": filename}


async def _list_artifacts_async(node: dict, path: str = PG_BACKUP_DIR) -> dict:
    """Walk the backup dir and return structured records (one per file/dir).
    The directory is owned by the `postgres` OS user so we must `sudo -n -u
    postgres` to read it; vagrant's passwordless sudo handles that."""
    safe = shlex.quote(path)
    # `find` from the postgres user.  -printf gives us type, size, mtime
    # (ISO 8601) and the filename in a single pipe-friendly line.
    cmd = (
        f"sudo -n -u postgres find {safe} -maxdepth 1 -mindepth 1 "
        f"-printf '%y|%s|%TY-%Tm-%TdT%TH:%TM:%.2TS|%f\\n' 2>/dev/null | sort -t'|' -k4"
    )
    res = await ssh_run(node["host"], cmd, node.get("user", "vagrant"),
                        node.get("port", 22), _key(node), timeout=30)
    artifacts = []
    for line in (res.get("stdout") or "").splitlines():
        parts = line.strip().split("|", 3)  # 3 splits → 4 fields
        if len(parts) < 4:
            continue
        ftype, fsize, fts, fname = parts
        try:
            fsize_int = int(fsize)
        except ValueError:
            fsize_int = 0
        meta = _classify(fname)
        if ftype == "d":
            # `du -sb` is more accurate for directory contents
            du_cmd = f"sudo -n -u postgres du -sb {safe}/{shlex.quote(fname)} 2>/dev/null | awk '{{print $1}}'"
            du_res = await ssh_run(node["host"], du_cmd, node.get("user", "vagrant"),
                                    node.get("port", 22), _key(node), timeout=10)
            try:
                fsize_int = int((du_res.get("stdout") or "0").strip().split()[0])
            except (ValueError, IndexError):
                pass
        artifacts.append({
            "name": fname,
            "type": "dir" if ftype == "d" else "file",
            "size": fsize_int,
            "mtime": fts,
            "tool": meta["tool"],
            "classified_ts": meta["ts"],
            "is_backup": meta["tool"] != "unknown",
        })
    # Total size of the dir
    total_cmd = f"sudo -n -u postgres du -sb {safe} 2>/dev/null | awk '{{print $1}}'"
    total_res = await ssh_run(node["host"], total_cmd, node.get("user", "vagrant"),
                               node.get("port", 22), _key(node), timeout=10)
    try:
        total = int((total_res.get("stdout") or "0").strip().split()[0])
    except (ValueError, IndexError):
        total = 0
    return {
        "host": node["host"],
        "name": node.get("name", ""),
        "path": path,
        "artifacts": artifacts,
        "total_size": total,
        "count": len(artifacts),
        "exit_code": res.get("exit_code", -1),
    }


async def reports_cluster_async(tools: Optional[list[str]] = None,
                                path: str = PG_BACKUP_DIR) -> dict:
    """Aggregate backup artifacts across every PG node.

    `tools` is an optional whitelist; when provided we only keep files whose
    classified tool is in the list (so the UI can filter to pg_dump only,
    etc.).
    """
    hosts = hosts_mod.PG_NODES
    coros = [_list_artifacts_async(hosts_mod.with_defaults(h), path=path) for h in hosts]
    results = await asyncio.gather(*coros, return_exceptions=True)
    by_host = []
    grand_total = 0
    grand_count = 0
    tool_totals: dict[str, dict] = {}
    for h, r in zip(hosts, results):
        if isinstance(r, Exception):
            by_host.append({
                "name": h["name"], "host": h["host"],
                "error": str(r), "artifacts": [], "count": 0, "total_size": 0,
            })
            continue
        filtered = r["artifacts"]
        if tools:
            filtered = [a for a in filtered if a["tool"] in tools]
        rt = sum(a["size"] for a in filtered)
        for a in filtered:
            t = a["tool"]
            bucket = tool_totals.setdefault(t, {"count": 0, "size": 0})
            bucket["count"] += 1
            bucket["size"] += a["size"]
        grand_total += rt
        grand_count += len(filtered)
        by_host.append({
            "name": r["name"],
            "host": r["host"],
            "path": r["path"],
            "artifacts": filtered,
            "count": len(filtered),
            "total_size": rt,
        })
    # Sort each host's artifacts by mtime desc
    for h in by_host:
        h["artifacts"].sort(key=lambda a: a["mtime"], reverse=True)
    return {
        "generated_at": datetime.utcnow().isoformat() + "Z",
        "path": path,
        "tool_filter": tools or [],
        "by_host": by_host,
        "totals": {
            "grand_total": grand_total,
            "grand_count": grand_count,
            "per_tool": tool_totals,
        },
    }


# ---------------------------------------------------------------------------
# File download
# ---------------------------------------------------------------------------

async def fetch_backup_file_async(node: dict, path: str,
                                  max_bytes: int = 50 * 1024 * 1024) -> dict:
    """Cat a backup file from the remote node and return it base64-encoded
    in the JSON response.  Limited to `max_bytes` (default 50 MB) to avoid
    blowing up the dashboard's memory; larger files should be scp'd
    directly."""
    size_cmd = f"stat -c '%s' {shlex.quote(path)} 2>/dev/null || stat -f '%z' {shlex.quote(path)}"
    size_res = await ssh_run(node["host"], size_cmd, node.get("user", "vagrant"),
                              node.get("port", 22), _key(node), timeout=10)
    try:
        size = int((size_res.get("stdout") or "").strip().split()[0])
    except Exception:
        size = 0
    if size > max_bytes:
        return {
            "ok": False, "error": f"file too large ({size} bytes > {max_bytes}); "
                                  f"use scp directly", "size": size, "path": path,
        }
    # base64-encode on the remote side to survive binary content over ssh
    cmd = f"base64 {shlex.quote(path)}"
    res = await ssh_run(node["host"], cmd, node.get("user", "vagrant"),
                        node.get("port", 22), _key(node), timeout=300)
    b64 = (res.get("stdout") or "").replace("\n", "")
    return {
        "ok": res.get("exit_code", -1) == 0 and bool(b64),
        "path": path,
        "size": size,
        "data_b64": b64,
        "stderr": res.get("stderr", ""),
        "exit_code": res.get("exit_code", -1),
    }
