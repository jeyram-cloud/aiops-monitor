# AI-Ops Monitor — Linux RPM Install

> **Prefer Docker?** See [`docker-build/INSTALL-LINUX.md`](docker-build/INSTALL-LINUX.md)
> for the full 7-step walkthrough (install Docker → build image → run container → verify → open).
> The RPM route below is for native installs on RHEL-family distros.

## Quick install (RHEL/CentOS/Rocky/AlmaLinux 8 or 9)

```bash
sudo dnf install -y python3 python3-pip python3-devel gcc make
sudo dnf localinstall ./aiops-monitor-1.0.0-1.linux.aarch64.rpm
sudo aiops-monitor-ctl enable
```

For x86_64 hosts, rebuild from the source RPM on the target host:

```bash
sudo dnf install -y rpm-build python3 python3-pip python3-devel gcc make
rpmbuild --rebuild aiops-monitor-1.0.0-1.linux.src.rpm
sudo dnf localinstall ~/rpmbuild/RPMS/x86_64/aiops-monitor-1.0.0-1.*.x86_64.rpm
sudo aiops-monitor-ctl enable
```

## What happens during install

1. Files are unpacked to `/opt/aiops-monitor/`
   (dashboard, app, patroni-cluster/ Vagrant definitions, README, requirements.txt).
2. The `%post` scriptlet runs `python3 -m venv` and `pip install -r requirements.txt`
   on the host. This builds a native Python venv for the host's CPU and Python version.
   (The RPM does **not** ship a prebuilt venv because cross-platform wheels (.so
   files) are not portable between Linux and macOS, and even between Linux variants
   — e.g. cryptography 42+ ships wheels using SVE2/bf16 instructions that trigger
   SIGILL on virtualized ARMv8.0 hosts like the bento/almalinux-9 box under
   Apple Virtualization. The pinned `cryptography==41.0.7` avoids this.)
3. A systemd unit (`aiops-monitor.service`) is installed; `enable --now` activates it.
4. The dashboard listens on `0.0.0.0:5050`.

## Open the dashboard

```
http://<host>:5050/hub.html
```

Available pages:
- `/hub.html`             — main hub
- `/exec-analyzer.html`   — SQL tuning advisor
- `/`                     — root redirect

## Service management

```bash
sudo aiops-monitor-ctl {start|stop|restart|status|enable|logs}
sudo systemctl status aiops-monitor
sudo journalctl -u aiops-monitor -f
```

Logs: `/var/log/aiops-monitor/aiops-monitor.log`

## Patroni HA cluster bundle

The RPM ships the Patroni-Setup Vagrant definitions under
`/opt/aiops-monitor/patroni-cluster/`. To bring them up on a host with Vagrant +
VirtualBox installed:

```bash
sudo aiops-patroni-up     # vagrant up + provision
sudo aiops-patroni-down   # vagrant halt / destroy
```

## Uninstall

```bash
sudo dnf remove aiops-monitor
sudo rm -rf /opt/aiops-monitor /etc/aiops-monitor /var/log/aiops-monitor
```

## Files installed

| Path                                                   | Purpose                          |
|--------------------------------------------------------|----------------------------------|
| `/opt/aiops-monitor/dashboard/`                        | FastAPI dashboard (HTML/JS/CSS)   |
| `/opt/aiops-monitor/app/`                              | Tooling modules                  |
| `/opt/aiops-monitor/patroni-cluster/`                  | Vagrant + Patroni HA definitions |
| `/opt/aiops-monitor/requirements.txt`                  | Python deps for venv rebuild     |
| `/opt/aiops-monitor/venv/`                             | Linux-native Python venv         |
| `/opt/aiops-monitor/bin/aiops-monitor`                 | Launcher                         |
| `/opt/aiops-monitor/bin/aiops-patroni-{up,down}`       | Vagrant helpers                  |
| `/etc/aiops-monitor/aiops-monitor.conf`                | Service config                   |
| `/usr/lib/systemd/system/aiops-monitor.service`        | systemd unit                     |
| `/usr/bin/aiops-monitor-ctl`                           | Convenience wrapper              |
| `/var/log/aiops-monitor/aiops-monitor.log`             | Service log                      |
