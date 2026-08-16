# Install Docker + Build the aiops-monitor Image — step by step (RHEL / AlmaLinux / Rocky / CentOS)

Tested on AlmaLinux 9.7 aarch64. Works the same on RHEL 9, Rocky 9, CentOS Stream 9, Fedora.

---

## Step 1 — Install Docker

```bash
# (one-time, optional) remove any old docker versions
sudo yum remove -y docker docker-client docker-client-latest docker-common \
    docker-latest docker-engine docker-ce docker-ce-cli 2>/dev/null

# add Docker's repo
sudo yum install -y yum-utils
sudo yum-config-manager --add-repo https://download.docker.com/linux/centos/docker-ce.repo

# install
sudo yum install -y docker-ce docker-ce-cli containerd.io \
    docker-buildx-plugin docker-compose-plugin
```

> If you're on **Ubuntu/Debian**, see the section at the bottom.

---

## Step 2 — Start and enable Docker on boot

```bash
sudo systemctl enable --now docker
```

Check it actually started:

```bash
sudo systemctl is-active docker
# → active

sudo systemctl status docker --no-pager | head -10
# → "Active: active (running)"

ls -la /var/run/docker.sock
# → srw-rw----. 1 root docker 0 ...  /var/run/docker.sock
```

If `active` doesn't show up:

```bash
sudo journalctl -xeu docker.service --no-pager | tail -30
# Common fixes:
sudo update-alternatives --set iptables /usr/sbin/iptables-legacy
sudo update-alternatives --set ip6tables /usr/sbin/ip6tables-legacy
sudo systemctl restart docker
```

---

## Step 3 — Add yourself to the docker group (so `sudo` isn't needed)

```bash
sudo usermod -aG docker $USER
newgrp docker          # refresh group, OR log out and log back in
docker ps              # test without sudo (should print header, no error)
```

If you'd rather keep using `sudo docker` for everything (more secure), skip this step.

---

## Step 4 — Get the source code (or use the prebuilt tarball)

You have two options. **Pick ONE:**

### Option A — Build from source (what you asked for)

```bash
# 4a.1 — get the source tarball (3 MB) onto the box
# Transfer /Users/jey/aiops-monitor-source-1.0.0.tar.gz from your Mac to /home/vagrant
#   (scp / Google Drive / USB stick)

cd ~
ls -lh aiops-monitor-source-1.0.0.tar.gz

# 4a.2 — extract
tar xzf aiops-monitor-source-1.0.0.tar.gz
ls -la docker-build/

# 4a.3 — confirm the Dockerfile is there
find ~/docker-build -name Dockerfile
# → /home/vagrant/docker-build/Dockerfile

# 4a.4 — build, using --platform that matches the host CPU
cd ~/docker-build

# aarch64 (Apple Silicon, AWS Graviton, this VM):
docker buildx build \
  --platform linux/arm64 \
  --tag aiops-monitor:1.0.0 \
  --load .

# x86_64 (Intel/AMD):
docker buildx build \
  --platform linux/amd64 \
  --tag aiops-monitor:1.0.0 \
  --load .

# Build takes 3-8 minutes the first time. Watch for:
#   "#22 DONE 0.5s"
#   "exporting to image"
#   "importing to docker"

# 4a.5 — verify the image is built
docker images | grep aiops-monitor
# → aiops-monitor  1.0.0  <image-id>  ...
```

### Option B — Skip the build, use the prebuilt image tarball (faster)

```bash
# Transfer /Users/jey/aiops-monitor-1.0.0-port9000-multi.tar (183 MB) from your Mac to /home/vagrant
cd ~
sudo docker load -i aiops-monitor-1.0.0-port9000-multi.tar
# → "Loaded image: aiops-monitor:1.0.0"
sudo docker images | grep aiops-monitor
```

Most folks prefer Option B because it's instant. Option A is for when you want
to change the source code first.

---

## Step 5 — Run the container

```bash
sudo docker run -d --name aiops \
  -p 9000:9000 \
  -v /home/vagrant/.vagrant.d:/home/aiops/.vagrant.d:ro \
  -v /home/vagrant/.ssh:/home/aiops/.ssh:ro \
  --restart unless-stopped \
  aiops-monitor:1.0.0
```

- `-d` — detached (background)
- `--name aiops` — name the container "aiops"
- `-p 9000:9000` — bind host port 9000 to container port 9000
- Two `-v` mounts — share Vagrant SSH keys read-only
- `--restart unless-stopped` — auto-start on host boot

---

## Step 6 — Verify

```bash
sudo docker ps
# → AI-Ops Monitor ... Up X seconds (healthy) ... 0.0.0.0:9000->9000/tcp

sudo docker logs --tail 10 aiops
# → "INFO:     Uvicorn running on http://0.0.0.0:9000"

curl -s -o /dev/null -w "%{http_code}\n" http://localhost:9000/hub.html
# → 200
```

---

## Step 7 — Open in browser

If you're on the host itself:
```
http://localhost:9000/hub.html
```

If you're on a remote laptop, forward the port over SSH:
```bash
ssh -L 9000:localhost:9000 user@citus01
# then open http://localhost:9000/hub.html
```

---

## If something goes wrong

**`docker: 'docker buildx build' requires 1 argument`** → you're missing the `.`
at the end (the build context). Run from inside `~/docker-build/`:
```bash
cd ~/docker-build
docker buildx build --platform linux/arm64 --tag aiops-monitor:1.0.0 --load .
```
(Make sure the line ends with a SPACE + `.`, not nothing.)

**`Unable to find image 'aiops-monitor:1.0.0' locally`** → the build never ran /
never produced the image. Re-run Step 4a or Step 4b.

**`Cannot connect to the Docker daemon`** → daemon died (reboot?). Re-run
`sudo systemctl start docker`.

**Port 9000 already in use on host:**
```bash
sudo docker rm -f aiops         # remove old
sudo docker run -d --name aiops -p 9001:9000 ... aiops-monitor:1.0.0
# now open http://localhost:9001/hub.html
```

---

## Ubuntu / Debian (instead of RHEL)

```bash
sudo apt-get update
sudo apt-get install -y ca-certificates curl gnupg
sudo install -m 0755 -d /etc/apt/keyrings
curl -fsSL https://download.docker.com/linux/ubuntu/gpg | \
    sudo gpg --dearmor -o /etc/apt/keyrings/docker.gpg
sudo chmod a+r /etc/apt/keyrings/docker.gpg

echo \
  "deb [arch=$(dpkg --print-architecture) signed-by=/etc/apt/keyrings/docker.gpg] \
  https://download.docker.com/linux/ubuntu $(. /etc/os-release && echo $VERSION_CODENAME) stable" | \
  sudo tee /etc/apt/sources.list.d/docker.list > /dev/null

sudo apt-get update
sudo apt-get install -y docker-ce docker-ce-cli containerd.io \
    docker-buildx-plugin docker-compose-plugin

sudo systemctl enable --now docker
sudo usermod -aG docker $USER
newgrp docker
```

Then continue from Step 4.

---

## TL;DR — copy-paste this block after sending the tarball

```bash
# install
sudo yum install -y yum-utils
sudo yum-config-manager --add-repo https://download.docker.com/linux/centos/docker-ce.repo
sudo yum install -y docker-ce docker-ce-cli containerd.io docker-buildx-plugin docker-compose-plugin

# start
sudo systemctl enable --now docker
sudo usermod -aG docker $USER
newgrp docker

# build (or use load — see OPTION above)
cd ~
tar xzf aiops-monitor-source-1.0.0.tar.gz
cd docker-build
docker buildx build --platform linux/arm64 --tag aiops-monitor:1.0.0 --load .

# run
sudo docker run -d --name aiops -p 9000:9000 \
  -v /home/vagrant/.vagrant.d:/home/aiops/.vagrant.d:ro \
  -v /home/vagrant/.ssh:/home/aiops/.ssh:ro \
  --restart unless-stopped \
  aiops-monitor:1.0.0

# verify
sudo docker ps | grep aiops
curl http://localhost:9000/hub.html
```
