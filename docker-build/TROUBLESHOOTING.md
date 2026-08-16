# Fixing "failed to connect to the docker API at unix:///var/run/docker.sock"

This error means **the Docker daemon isn't running**, or the user doesn't have
permission to talk to it. Tell your friend to run the steps below in order.

---

## 1. Is Docker installed at all?

```bash
docker --version
which docker
```

If nothing prints → Docker isn't installed. Install for your OS:

**RHEL / CentOS / AlmaLinux / Rocky / Fedora (this user's case):**
```bash
sudo yum install -y yum-utils
sudo yum-config-manager --add-repo https://download.docker.com/linux/centos/docker-ce.repo
sudo yum install -y docker-ce docker-ce-cli containerd.io docker-buildx-plugin docker-compose-plugin
```

**Debian / Ubuntu:**
```bash
sudo apt-get update
sudo apt-get install -y docker.io
```

**macOS / Windows:** install Docker Desktop from https://docker.com

---

## 2. Start the daemon and enable on boot

```bash
sudo systemctl enable --now docker
```

Then check it actually came up:

```bash
sudo systemctl status docker
```

You should see `active (running)`. If it failed, jump to **Step 5 (fix
daemon errors)** below.

---

## 3. Confirm the socket exists

```bash
ls -la /var/run/docker.sock
```

You should see something like:
```
srw-rw----. 1 root docker 0 Aug 16 13:30 /var/run/docker.sock
```

If it doesn't exist, the daemon really isn't running — go back to step 2.

---

## 4. Add yourself to the `docker` group (so `docker` works WITHOUT sudo)

```bash
sudo usermod -aG docker $USER
newgrp docker        # or log out and back in
docker ps            # test without sudo
```

If `docker ps` works → you're done, skip to **Running the aiops container**.

If you don't want to use the docker group (more secure), just keep using
`sudo docker ...` — the rest of this guide assumes `sudo`.

---

## 5. If systemctl start fails (daemon errors)

Most common causes:

### a) Old daemon conflict
```bash
sudo systemctl stop docker
sudo rm -rf /var/run/docker.pid
sudo systemctl start docker
```

### b) iptables / nftables conflict (RHEL/AlmaLinux/Rocky)
```bash
sudo update-alternatives --set iptables /usr/sbin/iptables-legacy
sudo update-alternatives --set ip6tables /usr/sbin/ip6tables-legacy
sudo systemctl restart docker
```

### c) Storage driver conflict
```bash
sudo cat /etc/docker/daemon.json
# if empty/missing, create it:
sudo tee /etc/docker/daemon.json > /dev/null << 'EOF'
{
  "storage-driver": "overlay2"
}
EOF
sudo systemctl restart docker
```

### d) SELinux blocking the socket (RHEL family)
```bash
sudo ausearch -m avc -ts recent | grep docker
sudo setsebool -P container_manage_cgroup on
sudo systemctl restart docker
```

### e) Check the journal for the real reason
```bash
sudo journalctl -xeu docker.service --no-pager | tail -40
```

The last lines almost always say what's wrong.

---

## 6. After docker is up: pull / load the aiops image

If your friend has the tarball you sent:

```bash
sudo docker load -i aiops-monitor-1.0.0-port9000-multi.tar
```

Otherwise, push the image to Docker Hub or GHCR first, then:

```bash
sudo docker pull <your-registry>/aiops-monitor:1.0.0
```

Verify:

```bash
sudo docker images | grep aiops-monitor
```

Should show `aiops-monitor  1.0.0  ...`.

---

## 7. Run the container

```bash
sudo docker run -d --name aiops \
  -p 9000:9000 \
  -v /home/vagrant/.vagrant.d:/home/aiops/.vagrant.d:ro \
  -v /home/vagrant/.ssh:/home/aiops/.ssh:ro \
  --restart unless-stopped \
  aiops-monitor:1.0.0
```

Confirm it's running:

```bash
sudo docker ps
sudo docker logs aiops    # should show "Uvicorn running on http://0.0.0.0:9000"
```

---

## 8. Open it

```
http://localhost:9000/hub.html
```

On a remote host, forward the port:

```bash
ssh -L 9000:localhost:9000 user@host
# then open http://localhost:9000/hub.html from your laptop
```

---

## TL;DR one-liner for RHEL-family (the VM in question)

```bash
sudo yum install -y docker-ce docker-ce-cli containerd.io && \
sudo systemctl enable --now docker && \
sudo docker load -i aiops-monitor-1.0.0-port9000-multi.tar && \
sudo docker run -d --name aiops -p 9000:9000 \
    -v /home/vagrant/.vagrant.d:/home/aiops/.vagrant.d:ro \
    -v /home/vagrant/.ssh:/home/aiops/.ssh:ro \
    --restart unless-stopped \
    aiops-monitor:1.0.0
```

If `systemctl start docker` fails, run `sudo journalctl -xeu docker.service`
and send me the output — that's what tells us exactly what's wrong.
