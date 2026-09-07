# AI-Ops Monitor — Docker Image

A multi-platform Docker image of the AI-assisted database operations dashboard:
PostgreSQL Patroni HA, Oracle 23ai, MySQL, MongoDB, Cassandra & Redis.

Works on **macOS (Apple Silicon + Intel)**, **Windows (Docker Desktop / WSL2)**,
and **Linux** (x86_64 + aarch64) — one image, one command.

The container stack exposes:

| Service             | URL pattern (auto-detected from host `/etc/hosts`) | Purpose                                  |
|---------------------|---------------------------------------------------|------------------------------------------|
| **DBMON Console**   | `http://<host>:5050/hub.html`                    | Hub / landing page (PostgreSQL, MongoDB…) |
| **PostgreSQL page** | `http://<host>:5050/postgres.html`               | Patroni HA monitor / pgBadger / etc.     |
| **MongoDB dashboards** *(external)* | `http://<host>:5055/dashboards/overview` | mongo-exporter → Prometheus → Grafana    |

> `<host>` is the primary non-loopback IPv4 entry from **the Linux machine's
> `/etc/hosts`** — the same machine Docker is installed on. The dashboard reads
> it from a new `GET /api/host-info` endpoint, so any links the hub generates
> always target the Docker host even when the browser reached the hub via a
> different IP or DNS name. The detected host is shown as a `🌐` pill on the
> hub page so you can confirm which IP was used.

> **Note:** This image ships **only the dashboard** by default. The hub shows
> cards for Oracle, MongoDB dashboards, etc. as informational placeholders
> unless you run them on the matching port. The MongoDB card links to
> `http://<host>:5055/dashboards/overview`, so start your mongo-exporter /
> Prometheus / Grafana stack on the Linux machine (or another container
> reachable at `<host>:5055`) and the link will open the right page.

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

Open from any machine that can reach the Docker host:

> http://&lt;linux-machine&gt;:5050/hub.html

You can find the IP the dashboard will use with:

```bash
grep -v '^#' /etc/hosts | awk '$1 ~ /^[0-9]/ && $1 != "127.0.0.1" {print "  "$0; exit}'
# e.g. → 192.168.22.130 aiops-host
```

The PostgreSQL card on the hub opens `/postgres.html` (Patroni monitor /
pgBadger / schema explorer), which works against any PostgreSQL instances
you have configured on the host (via Vagrant + Patroni).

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

Brings up just the dashboard container on **5050** (hub at `/hub.html`,
postgres at `/postgres.html`). This is the recommended minimal setup — no
sidecar databases, no LLM, no pgAdmin.

If you later want to bundle Oracle 23c Free or pgAdmin 4 alongside the
dashboard, see [`PUBLISH.md`](PUBLISH.md) for the sidecar snippets.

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
- Pure Python image, no extra C extensions, no sidecar databases

## Configuration

| Env var              | Default | Purpose                              |
|----------------------|---------|--------------------------------------|
| `AIOPS_MONITOR_PORT` | `5050`  | Port uvicorn listens on              |

## Volumes (all optional)

| Mount                                | Purpose                                  |
|--------------------------------------|------------------------------------------|
| `/home/aiops/.vagrant.d` (optional)  | Share Vagrant SSH keys with the host     |
| `/home/aiops/.ssh` (optional)        | Share SSH keys                            |
| `/etc/hosts` (read-only)             | Lets the hub detect the Linux host IP    |
| `aiops-data` (compose volume)        | Persist runtime state                    |

## Logs

```bash
docker logs -f aiops-monitor
```

## Stop / remove

```bash
# stop + remove containers but keep data:
docker compose down

# stop + remove containers AND delete all data:
docker compose down -v
```
