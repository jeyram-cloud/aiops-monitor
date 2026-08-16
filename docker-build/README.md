# AI-Ops Monitor — Docker Image

A multi-platform Docker image of the AI-assisted database operations dashboard:
PostgreSQL Patroni HA, Oracle 23ai, MySQL, MongoDB, Cassandra & Redis.

Works on **macOS (Apple Silicon + Intel)**, **Windows (Docker Desktop / WSL2)**,
and **Linux** (x86_64 + aarch64) — one image, one command.

The container exposes port **9000**.

---

## Quick start (any OS)

```bash
docker run -d --name aiops -p 9000:9000 \
  -v ~/.vagrant.d:/home/aiops/.vagrant.d:ro \
  -v ~/.ssh:/home/aiops/.ssh:ro \
  --restart unless-stopped \
  ghcr.io/jeyram-cloud/aiops-monitor:1.0.0

# open in your browser:
open http://localhost:9000/hub.html
```

The container exposes port **9000**. Below are platform-specific notes.

### macOS (Apple Silicon — M1 / M2 / M3 / M4)
Works out of the box. Docker Desktop pulls the `linux/arm64` variant automatically.

```bash
docker run -d --name aiops -p 9000:9000 \
  -v ~/.vagrant.d:/home/aiops/.vagrant.d:ro \
  -v ~/.ssh:/home/aiops/.ssh:ro \
  --restart unless-stopped \
  ghcr.io/jeyram-cloud/aiops-monitor:1.0.0
open http://localhost:9000/hub.html
```

### macOS (Intel)
Works out of the box. Docker Desktop pulls the `linux/amd64` variant automatically.

### Windows (Docker Desktop)
Windows always uses the `linux/amd64` variant inside the WSL2 VM backend. Use
**PowerShell** or **Windows Terminal**. Replace `~/.vagrant.d` with the Windows
path (`C:\Users\<you>\.vagrant.d`) if you want to mount Vagrant keys, or omit
the volume mounts if you only need the dashboard.

```powershell
docker run -d --name aiops -p 9000:9000 `
  -v ${HOME}\.vagrant.d:/home/aiops/.vagrant.d:ro `
  -v ${HOME}\.ssh:/home/aiops/.ssh:ro `
  --restart unless-stopped `
  ghcr.io/jeyram-cloud/aiops-monitor:1.0.0
start http://localhost:9000/hub.html
```

### Linux (server / VM)

```bash
docker run -d --name aiops -p 9000:9000 \
  -v ~/.vagrant.d:/home/aiops/.vagrant.d:ro \
  -v ~/.ssh:/home/aiops/.ssh:ro \
  --restart unless-stopped \
  ghcr.io/jeyram-cloud/aiops-monitor:1.0.0

# open in your browser or via curl:
curl http://localhost:9000/hub.html
```

On a remote Linux server, forward port 9000 over SSH if you're not on the host:
```bash
ssh -L 9000:localhost:9000 user@server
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
- `aiops-monitor` — dashboard on **9000**
- `aiops-ollama`  — Ollama LLM sidecar on **11434** (optional, for SQL tuning advice)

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

## Configuration

| Env var              | Default | Purpose                              |
|----------------------|---------|--------------------------------------|
| `AIOPS_MONITOR_PORT` | `9000`  | Port uvicorn listens on              |

## Volumes (all optional)

| Mount                                | Purpose                                  |
|--------------------------------------|------------------------------------------|
| `/home/aiops/.vagrant.d` (optional)  | Share Vagrant SSH keys with the host     |
| `/home/aiops/.ssh` (optional)        | Share SSH keys                            |
| `aiops-data` (compose volume)        | Persist runtime state                    |

## Logs

```bash
docker logs -f aiops
```

## Stop / remove

```bash
docker stop aiops
docker rm   aiops
```
