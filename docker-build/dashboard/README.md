# Vagrant VM Monitoring Dashboard

A FastAPI + plain HTML/JS dashboard for monitoring a Vagrant VM cluster over SSH.

## What it does

**Left sidebar:**
- View PostgreSQL / MySQL / Redis logs (last 200 lines)
- Check CPU, memory, disk, I/O stats
- Run an OS command on a host and see stdout/stderr/exit code

**Backend (FastAPI, async SSH):**

| Endpoint | Purpose |
|---|---|
| `GET /metrics/cpu` | `top -bn1`, load average, cores |
| `GET /metrics/memory` | `free -m` parsed, plus swap |
| `GET /metrics/disk` | `df -h` + `df -i` parsed |
| `GET /metrics/io` | `iostat -dx 1 2` (if installed) + `/proc/diskstats` |
| `GET /logs/postgres` | tail last 200 lines of PG log (auto-resolves path) |
| `GET /logs/mysql` | tail last 200 lines of MySQL/MariaDB log |
| `GET /logs/redis` | tail last 200 lines of Redis log |
| `POST /os/run` | body `{"command": "ls -ltr", "host": "pgnode1"}` |

All endpoints accept `?host=pgnode1` (or alias `node1`, or IP). Default = first host.

## How to run

```bash
cd ~/ai-ops-mcp
source venv/bin/activate
uvicorn dashboard.app:app --host 0.0.0.0 --port 8090 --reload
```

Then open **http://localhost:8090** in a browser.

## SSH setup (already done for your pgnodes)

- Public key: `~/.ssh/id_rsa` on the Mac
- All 6 pgnodes accept key-based SSH as `vagrant@192.168.32.130-135`
- Inventory is in `dashboard/hosts.py` — edit it to add or rename VMs

## Adding a new feature

Use this pattern with the LLM:

> *"Add a new MCP endpoint that monitors PostgreSQL replication lag. Generate the FastAPI code, the SSH command, and the frontend button + JS."*

The LLM should produce:

1. A `@app.get("/metrics/pg/replication")` in `dashboard/app.py`
2. The SSH command (e.g. `psql -c "SELECT * FROM pg_stat_replication;"` or a query against `pg_stat_replication`)
3. A `<button data-action="metric" data-target="pg_replication">` in `static/index.html`
4. A `showMetric("pg_replication")` case in `static/app.js` (or rely on the existing generic metric handler)
