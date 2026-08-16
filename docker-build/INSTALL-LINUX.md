# Install Docker + Build + Run the aiops-monitor Image — step by step

**Target OS:** RHEL 9 / AlmaLinux 9 / Rocky Linux 9 / CentOS Stream 9 / Fedora.
**Tested on:** AlmaLinux 9.7 (aarch64).
**Dashboard port:** 9000 (host) → 9000 (container).

---

## Step 1 — Install Docker + git (RHEL/AlmaLinux/Rocky/CentOS)

```bash
sudo yum install -y yum-utils git
sudo yum-config-manager --add-repo https://download.docker.com/linux/centos/docker-ce.repo
sudo yum install -y docker-ce docker-ce-cli containerd.io \
    docker-buildx-plugin docker-compose-plugin
```

## Step 2 — Start and enable Docker

```bash
sudo systemctl enable --now docker
sudo systemctl is-active docker    # → "active"
ls -la /var/run/docker.sock       # → socket file exists
```

## Step 3 — Optionally skip `sudo` for docker

```bash
sudo usermod -aG docker $USER
newgrp docker
docker ps
```

## Step 4 — Get the build source, then build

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

The dot `.` at the end is the PATH argument Docker needs.

## Step 5 — Run the container

```bash
sudo docker run -d --name aiops -p 9000:9000 \
  -v /home/vagrant/.vagrant.d:/home/aiops/.vagrant.d:ro \
  -v /home/vagrant/.ssh:/home/aiops/.ssh:ro \
  --restart unless-stopped \
  aiops-monitor:1.0.0
```

## Step 6 — Verify

```bash
sudo docker ps | grep aiops           # → Up X seconds (healthy)
sudo docker logs --tail 5 aiops       # → "Uvicorn running on http://0.0.0.0:9000"
curl -s -o /dev/null -w "%{http_code}\n" http://localhost:9000/hub.html   # → 200
```

## Step 7 — Open in browser

```
http://localhost:9000/hub.html
```

---

## Alternative: skip the build, just pull from ghcr.io

If you've made the container public on GitHub Container Registry:

```bash
docker run -d --name aiops -p 9000:9000 \
  -v /home/vagrant/.vagrant.d:/home/aiops/.vagrant.d:ro \
  -v /home/vagrant/.ssh:/home/aiops/.ssh:ro \
  --restart unless-stopped \
  ghcr.io/jeyram-cloud/aiops-monitor:1.0.0
```

That single command is the goal — Steps 1-3 only if you don't already have Docker installed.

---

## Troubleshooting

| Symptom | Fix |
|---------|-----|
| `failed to connect to the docker API at unix:///var/run/docker.sock` | Step 2 — daemon not running: `sudo systemctl start docker` |
| `Unable to find image 'aiops-monitor:1.0.0' locally` | Step 4 — image not built: run the `docker buildx build` line above |
| `permission denied while trying to connect to the Docker daemon socket` | Step 3 — group membership, or prefix every docker command with `sudo` |
| `docker buildx build` says "requires 1 argument" | Step 4 — the trailing `.` (PATH) was missing |
| Port 9000 already in use on host | Edit `-p 9000:9000` to `-p 9090:9000` (or any free port) |
| Container starts but `/hub.html` returns 404 | `sudo docker logs aiops` — usually a Python import error |
