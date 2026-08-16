# aiops-monitor

AI-assisted database operations dashboard packaged as a single Docker image and an
installable RPM. One image runs on **macOS, Windows, and Linux** — pull, run, open the
browser.

![Dashboard screenshot](docs/hub.png)

---

## What's in here

| Path                                  | What                                                        |
|---------------------------------------|-------------------------------------------------------------|
| `docker-build/`                       | Multi-platform Dockerfile + compose + launcher              |
| `docker-build/Dockerfile`             | Multi-stage build, `linux/arm64` + `linux/amd64`            |
| `docker-build/dashboard/static/hub.html` | The hub page (PostgreSQL / Oracle / MySQL / Mongo / Cassandra) |
| `docker-build/bin/aiops-monitor-docker` | Container launcher (logs to stdout/stderr)                |
| `aiops-monitor.spec`                  | RPM spec — builds the `.rpm` package                       |
| `INSTALL.md`                          | RPM install guide (Linux distros)                          |
| `docker-build/INSTALL-LINUX.md`       | Docker install + build walkthrough                          |
| `docker-build/PUBLISH.md`             | How to publish to ghcr.io so `docker pull` works           |
| `docker-build/TROUBLESHOOTING.md`     | Common daemon / socket / pull-access fixes                 |

---

## Quick start (any OS) — once you've published to ghcr.io

```bash
docker run -d --name aiops -p 9000:9000 \
  -v ~/.vagrant.d:/home/aiops/.vagrant.d:ro \
  -v ~/.ssh:/home/aiops/.ssh:ro \
  --restart unless-stopped \
  ghcr.io/jeyram-cloud/aiops-monitor:1.0.0

open http://localhost:9000/hub.html
```

If you pulled the image as a tarball:

```bash
docker load -i aiops-monitor-1.0.0-port9000-multi.tar
docker run -d --name aiops -p 9000:9000 ... aiops-monitor:1.0.0
```

---

## Build the image yourself

```bash
cd docker-build
docker buildx build \
    --platform linux/arm64,linux/amd64 \
    --tag aiops-monitor:1.0.0 \
    --output type=image .
```

Build takes 3-8 minutes. Verified multi-arch: pulling per-platform works.

> **Installing Docker from scratch + building the image on a fresh Linux box?**
> See [`docker-build/INSTALL-LINUX.md`](docker-build/INSTALL-LINUX.md) for the
> full 7-step walkthrough (install Docker → start daemon → build → run → verify
> → open in browser). Tested on AlmaLinux 9.7 aarch64.

---

## Install the RPM (alternative to Docker)

See [`INSTALL.md`](INSTALL.md). Works on RHEL, AlmaLinux, Rocky, CentOS Stream, Fedora.

---

## Dashboard features

- **PostgreSQL Patroni HA cluster** — bring up / tear down / status
- **Oracle 23ai** — AWR reports, wait events, top SQL, tuning advisor
- **MySQL, MongoDB, Cassandra, Redis** — quick links to each monitor console
- **AI-powered SQL tuning** — Ollama LLM sidecar (optional)

---

## Architecture

```
┌────────────────────────────────────────────┐
│ Browser: http://localhost:9000/hub.html    │
└──────────────────┬─────────────────────────┘
                   │
        ┌──────────▼──────────┐
        │ aiops-monitor:9000  │  FastAPI dashboard
        │ (FastAPI + Jinja2)  │  + Patroni toolkit
        └──────────┬──────────┘
                   │ SSH (paramiko)
        ┌──────────▼───────────┐
        │ Vagrant VMs          │  citus01, pg-node-{1,2,3}
        │ / Patroni cluster    │  Oracle 23ai Free container
        │ / Oracle / MySQL …   │  Mongo / Cassandra / Redis
        └──────────────────────┘
```

---

## Versions

| Component | Version |
|-----------|---------|
| Image     | 1.0.0   |
| Python    | 3.11    |
| FastAPI   | latest  |
| uvicorn   | 0.x     |

---

## Author

- GitHub: [@jeyram-cloud](https://github.com/jeyram-cloud)

## License

MIT — see [`LICENSE`](LICENSE).
