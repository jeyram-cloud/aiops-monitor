# AI-Ops Monitor — Docker Image

A multi-platform Docker image of the AI-assisted database operations dashboard:
PostgreSQL Patroni HA, Oracle 23ai, MySQL, MongoDB, Cassandra & Redis.

Works on **macOS (Apple Silicon + Intel)**, **Windows (Docker Desktop / WSL2)**,
and **Linux** (x86_64 + aarch64) — one image, one command.

The container stack exposes:

| Service               | URL pattern (auto-detected from host `/etc/hosts`) | Purpose                                  |
|-----------------------|---------------------------------------------------|------------------------------------------|
| **DBMON Console**     | `http://<host>:5050/hub.html`                    | Hub / landing page (PostgreSQL, Oracle…) |
| **PostgreSQL page**   | `http://<host>:5050/postgres.html`               | Patroni HA monitor / pgBadger / etc.     |
| **pgAdmin 4**         | `http://<host>:5051`                             | PostgreSQL web SQL console               |
| **Oracle 23c Free**   | `http://<host>:4001/?container=free23c`          | ORDS / SQL Developer Web                 |
| **Oracle TNS**        | `<host>:1521` (service `FREE`)                 | Direct Oracle client (SQL*Plus, JDBC)    |
| **Ollama LLM**        | `http://<host>:11434` (optional)                 | Offline LLM for SQL tuning advice        |

> `<host>` is the primary non-loopback IPv4 entry from **the Linux machine's
> `/etc/hosts`** — the same machine Docker is installed on. The dashboard reads
> it from a new `GET /api/host-info` endpoint, so Oracle / pgAdmin links always
> target the Docker host even when the browser reached the hub via a different
> IP or DNS name. The detected host is shown as a `🌐` pill on the hub page so
> you can confirm which IP was used.

### How the Linux host IP is detected

1. **Primary:** `docker-compose.yml` mounts the Linux machine's `/etc/hosts`
   into the dashboard container at `/etc/hosts:ro`. The API reads the first
   non-loopback IPv4 entry (e.g. `192.168.22.130 myhost`).
2. **Fallback (compose):** if `/etc/hosts` doesn't list a usable IP, the API
   asks the kernel which source IP it would use to reach `8.8.8.8` (UDP
   socket trick — no extra dependencies, works inside any container).
3. **Fallback (single container):** for plain `docker run`, the build bakes a
   copy of `/etc/hosts` at image build time, used as a secondary fallback.
4. **Last resort:** `window.location.hostname` — whatever IP the browser used.

---

## Quick start (any OS) — recommended

```bash
docker compose up -d
```

Wait ~30 s for Oracle 23c to initialise, then open from any machine that can
reach the Docker host:

> http://&lt;linux-machine&gt;:5050/hub.html

You can find the IP the dashboard will use with:

```bash
grep -v '^#' /etc/hosts | awk '$1 ~ /^[0-9]/ && $1 != "127.0.0.1" {print "  "$0; exit}'
# e.g. → 192.168.22.130 aiops-host
```

From the hub, click **PostgreSQL** (opens `postgres.html` on the same port) or
**Oracle Database** (opens ORDS on port 4001 of the same host). pgAdmin 4 is
exposed separately on port **5051** of the same host
(login `admin@aiops.local` / `aiopsadmin`).

Default Oracle credentials baked into the compose stack:
`system / aiopsoracle` and `aiops / aiopsoracle` (app user, pluggable `FREEPDB1`).

---

## Quick start (single container, dashboard only)

The container exposes port **5050**.

```bash
docker run -d --name aiops -p 5050:5050 \
  -v ~/.vagrant.d:/home/aiops/.vagrant.d:ro \
  -v ~/.ssh:/home/aiops/.ssh:ro \
  --restart unless-stopped \
  ghcr.io/jeyram-cloud/aiops-monitor:1.0.0

# open in your browser:
open http://localhost:5050/hub.html
```

The container exposes port **5050**. Below are platform-specific notes.

### macOS (Apple Silicon — M1 / M2 / M3 / M4)
Works out of the box. Docker Desktop pulls the `linux/arm64` variant automatically.

```bash
docker run -d --name aiops -p 5050:5050 \
  -v ~/.vagrant.d:/home/aiops/.vagrant.d:ro \
  -v ~/.ssh:/home/aiops/.ssh:ro \
  --restart unless-stopped \
  ghcr.io/jeyram-cloud/aiops-monitor:1.0.0
open http://localhost:5050/hub.html
```

### macOS (Intel)
Works out of the box. Docker Desktop pulls the `linux/amd64` variant automatically.

### Windows (Docker Desktop)
Windows always uses the `linux/amd64` variant inside the WSL2 VM backend. Use
**PowerShell** or **Windows Terminal**. Replace `~/.vagrant.d` with the Windows
path (`C:\Users\<you>\.vagrant.d`) if you want to mount Vagrant keys, or omit
the volume mounts if you only need the dashboard.

```powershell
docker run -d --name aiops -p 5050:5050 `
  -v ${HOME}\.vagrant.d:/home/aiops/.vagrant.d:ro `
  -v ${HOME}\.ssh:/home/aiops/.ssh:ro `
  --restart unless-stopped `
  ghcr.io/jeyram-cloud/aiops-monitor:1.0.0
start http://localhost:5050/hub.html
```

### Linux (server / VM)

```bash
docker run -d --name aiops -p 5050:5050 \
  -v ~/.vagrant.d:/home/aiops/.vagrant.d:ro \
  -v ~/.ssh:/home/aiops/.ssh:ro \
  --restart unless-stopped \
  ghcr.io/jeyram-cloud/aiops-monitor:1.0.0

# open in your browser or via curl:
curl http://localhost:5050/hub.html
```

On a remote Linux server, forward port 5050 over SSH if you're not on the host:
```bash
ssh -L 5050:localhost:5050 user@server
```

> **Need to install Docker + build the image from source first?**
> See [`INSTALL-LINUX.md`](INSTALL-LINUX.md) for the full 7-step walkthrough
> (install Docker → start daemon → build from source → run → verify → open in browser).

---

## docker compose

```bash
docker compose up -d
```

Brings up:
- `aiops-monitor` — dashboard on **5050** (hub at `/hub.html`, postgres at `/postgres.html`)
- `aiops-pgadmin` — pgAdmin 4 on **5051** (login `admin@aiops.local` / `aiopsadmin`)
- `aiops-oracle-free` — Oracle 23c Free on **1521** (TNS) and **4001** (ORDS / SQL Developer Web)
- `aiops-ollama` — Ollama LLM sidecar on **11434** (optional, for SQL tuning advice)

The first `docker compose up` downloads ~2 GB of Oracle 23c Free image and takes
~60-90 s for the database to initialise. Watch progress with:

```bash
docker compose logs -f oracle-free
```

When you see `DATABASE IS READY TO USE!`, refresh `http://127.0.0.1:5050/hub.html`
in your browser and click the Oracle card.

---

## Build locally (multi-arch)

```bash
# Both platforms into a single image:
docker buildx build --platform linux/arm64,linux/amd64 \
  -t aiops-monitor:1.0.0 --load .

# Or to load both into the local daemon as a manifest list:
docker buildx build --platform linux/arm64,linux/amd64 \
  -t aiops-monitor:1.0.0 --output type=image .
```

After `--load`, Docker Desktop automatically picks the native platform when you
`docker run`. To test the other platform locally, force it:

```bash
docker run --rm --platform linux/amd64 aiops-monitor:1.0.0 uname -m
# → x86_64

docker run --rm --platform linux/arm64 aiops-monitor:1.0.0 uname -m
# → aarch64
```

---

## What's inside

- `python:3.11-slim` base
- Linux-native virtualenv at `/opt/aiops-monitor/venv`
- FastAPI dashboard at `/opt/aiops-monitor/dashboard`
- Patroni HA cluster definitions at `/opt/aiops-monitor/patroni-cluster`
- Non-root `aiops` user
- `tini` for clean PID-1 signal handling
- Built-in `HEALTHCHECK` against `/hub.html`
- (compose stack) `dpage/pgadmin4:8` and `gvenzl/oracle-free:23.6-slim` sidecars

## Configuration

| Env var              | Default | Purpose                              |
|----------------------|---------|--------------------------------------|
| `AIOPS_MONITOR_PORT` | `5050`  | Port uvicorn listens on              |

## Volumes (all optional)

| Mount                                | Purpose                                  |
|--------------------------------------|------------------------------------------|
| `/home/aiops/.vagrant.d` (optional)  | Share Vagrant SSH keys with the host     |
| `/home/aiops/.ssh` (optional)        | Share SSH keys                            |
| `aiops-data` (compose volume)        | Persist runtime state                    |
| `pgadmin-data` (compose volume)      | Persist pgAdmin settings / server list   |
| `oracle-data` (compose volume)       | Persist Oracle datafiles (≈ 5 GB)        |

## Logs

```bash
# dashboard:
docker logs -f aiops-monitor

# Oracle 23c initialisation (~60-90 s on first run):
docker logs -f aiops-oracle-free

# pgAdmin:
docker logs -f aiops-pgadmin
```

## Stop / remove

```bash
# stop + remove containers but keep data:
docker compose down

# stop + remove containers AND delete all data (Postgres, Oracle, pgAdmin):
docker compose down -v
```
