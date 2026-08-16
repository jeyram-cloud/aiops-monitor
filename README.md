# aiops-monitor

AI-assisted database operations dashboard packaged as a single Docker image and an
installable RPM. One image runs on **macOS, Windows, and Linux** — pull, run, open the
browser.

Supports **PostgreSQL Patroni HA**, **Oracle 23ai Free**, **MySQL**, **MongoDB**,
**Cassandra**, **Redis** plus an optional **Ollama** AI summarizer.

![Dashboard screenshot](docs/hub.png)

---

## ⚡ Fast path — `docker pull` (any OS)

If you've already published the image (or you're using a host where it's already
pulled), one command gets you the dashboard on **port 9000**:

```bash
docker run -d --name aiops -p 9000:9000 \
  -v ~/.vagrant.d:/home/aiops/.vagrant.d:ro \
  -v ~/.ssh:/home/aiops/.ssh:ro \
  --restart unless-stopped \
  ghcr.io/jeyram-cloud/aiops-monitor:1.0.0

open http://localhost:9000/hub.html   # macOS
# or visit http://localhost:9000/hub.html in any browser
```

> **Need Docker installed first, or want to build the image yourself?**
> Follow the 7 steps below.

---

## 📦 7-step install + build + run on Linux (RHEL/AlmaLinux/Rocky/CentOS)

Tested on **AlmaLinux 9.7 aarch64** and RHEL 9 x86_64. Same procedure on
Rocky 9, CentOS Stream 9, Fedora.

### Step 1 — Install Docker + git (RHEL/AlmaLinux/Rocky/CentOS)

```bash
sudo yum install -y yum-utils git
sudo yum-config-manager --add-repo https://download.docker.com/linux/centos/docker-ce.repo
sudo yum install -y docker-ce docker-ce-cli containerd.io \
    docker-buildx-plugin docker-compose-plugin
```

### Step 2 — Start and enable Docker

```bash
sudo systemctl enable --now docker
sudo systemctl is-active docker    # → "active"
ls -la /var/run/docker.sock       # → socket file exists
```

### Step 3 — Optionally skip `sudo` for docker

```bash
sudo usermod -aG docker $USER
newgrp docker
docker ps
```

### Step 4 — Get the build source, then build

Either clone this repo (recommended) or extract the source tarball:

```bash
# Option A — git clone (recommended, gets you the latest tagged release)
cd /root
git clone https://github.com/jeyram-cloud/aiops-monitor.git
cd aiops-monitor/docker-build

# Option B — extract the source tarball (offline / no internet for git)
# transfer /Users/jey/aiops-monitor-source-1.0.0.tar.gz (3 MB) onto the box first
cd /root
tar xzf aiops-monitor-source-1.0.0.tar.gz
cd aiops-monitor/docker-build

find . -name Dockerfile        # verify the file exists
```

Now build (works either way):

```bash
# aarch64 (this VM):
docker buildx build \
  --platform linux/arm64 \
  --tag aiops-monitor:1.0.0 \
  --load .

# x86_64 (Intel/AMD):
docker buildx build \
  --platform linux/amd64 \
  --tag aiops-monitor:1.0.0 \
  --load .

docker images | grep aiops-monitor     # confirm built
```

> The trailing `.` is the **PATH** argument Docker needs — without it,
> `docker buildx build` errors with *"requires 1 argument"*.

### Step 5 — Run the container

```bash
sudo docker run -d --name aiops -p 9000:9000 \
  -v /home/vagrant/.vagrant.d:/home/aiops/.vagrant.d:ro \
  -v /home/vagrant/.ssh:/home/aiops/.ssh:ro \
  --restart unless-stopped \
  aiops-monitor:1.0.0
```

### Step 6 — Verify

```bash
sudo docker ps | grep aiops           # → Up X seconds (healthy)
sudo docker logs --tail 5 aiops       # → "Uvicorn running on http://0.0.0.0:9000"
curl -s -o /dev/null -w "%{http_code}\n" http://localhost:9000/hub.html   # → 200
```

### Step 7 — Open in browser

```
http://localhost:9000/hub.html
```

---

## 🛠 macOS & Windows

Same image, same command — Docker Desktop picks the right platform automatically.

```bash
docker run -d --name aiops -p 9000:9000 \
  -v ~/.vagrant.d:/home/aiops/.vagrant.d:ro \
  -v ~/.ssh:/home/aiops/.ssh:ro \
  --restart unless-stopped \
  ghcr.io/jeyram-cloud/aiops-monitor:1.0.0
```

- **macOS (Apple Silicon):** pulls `linux/arm64` automatically.
- **macOS (Intel):** pulls `linux/amd64` automatically.
- **Windows (Docker Desktop / WSL2):** always pulls `linux/amd64`. Replace
  `~/.vagrant.d` with `C:\Users\<you>\.vagrant.d` if you want to mount
  Vagrant keys, or omit the volume mounts if you only need the dashboard.

---

## 📋 Dashboard features

- **PostgreSQL Patroni HA cluster** — bring up / tear down / status
- **Oracle 23ai Free** — AWR reports, wait events, top SQL, tuning advisor
- **MySQL, MongoDB, Cassandra, Redis** — quick links to each monitor console
- **AI-powered SQL tuning** — Ollama LLM sidecar (optional)
- **Tech selector hub** — Postgres / Oracle / MySQL / Mongo / Cassandra
  (no other tools exposed by default)

---

## 🏗 Architecture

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

## 🧩 What's in here

| Path                                       | What                                                |
|--------------------------------------------|-----------------------------------------------------|
| `docker-build/`                            | Multi-platform Dockerfile + compose + launcher      |
| `docker-build/Dockerfile`                  | Multi-stage build, `linux/arm64` + `linux/amd64`    |
| `docker-build/dashboard/static/hub.html`   | The hub page (PostgreSQL / Oracle / MySQL / Mongo / Cassandra) |
| `docker-build/bin/aiops-monitor-docker`    | Container launcher (logs to stdout/stderr)          |
| `docker-build/docker-compose.yml`          | One-command bring-up                                |
| `aiops-monitor.spec`                       | RPM spec — builds the `.rpm` package                |
| `aiops-monitor.service`                    | systemd unit                                        |
| `aiops-monitor.conf`                       | runtime config                                      |
| `INSTALL.md`                               | RPM install guide (Linux distros)                   |
| `docker-build/INSTALL-LINUX.md`            | Docker install + build walkthrough                  |
| `docker-build/PUBLISH.md`                  | How to publish to ghcr.io so `docker pull` works    |
| `docker-build/TROUBLESHOOTING.md`          | Common daemon / socket / pull-access fixes          |

---

## 🔨 Install the RPM (alternative to Docker)

See [`INSTALL.md`](INSTALL.md). Works on RHEL, AlmaLinux, Rocky, CentOS Stream, Fedora.

---

## 🔧 Troubleshooting

| Symptom | Fix |
|---------|-----|
| `failed to connect to the docker API at unix:///var/run/docker.sock` | Step 2 — daemon not running: `sudo systemctl start docker` |
| `Unable to find image 'aiops-monitor:1.0.0' locally` | Step 4 — image not built: run the `docker buildx build` line above |
| `permission denied while trying to connect to the Docker daemon socket` | Step 3 — group membership, or prefix every docker command with `sudo` |
| `docker buildx build` says "requires 1 argument" | Step 4 — the trailing `.` (PATH) was missing |
| Port 9000 already in use on host | Edit `-p 9000:9000` to `-p 9090:9000` (or any free port) |
| Container starts but `/hub.html` returns 404 | `sudo docker logs aiops` — usually a Python import error |

More in [`docker-build/TROUBLESHOOTING.md`](docker-build/TROUBLESHOOTING.md).

---

## 📦 Versions

| Component | Version |
|-----------|---------|
| Image     | 1.0.0   |
| Python    | 3.11    |
| FastAPI   | latest  |
| uvicorn   | 0.x     |

---

## 👤 Author

- GitHub: [@jeyram-cloud](https://github.com/jeyram-cloud)

## 📜 License

MIT — see [`LICENSE`](LICENSE).
