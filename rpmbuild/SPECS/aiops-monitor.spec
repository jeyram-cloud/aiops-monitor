%global         debug_package %{nil}
Name:           aiops-monitor
Version:        1.0.0
Release:        1
Summary:        AI-Ops Monitor — AI-assisted PostgreSQL/Oracle/Redis/Mongo/Cassandra dashboard with Patroni HA cluster toolkit
License:        MIT
URL:            https://github.com/jeyram-cloud/aiops-monitor
BuildArch: aarch64
AutoReqProv:    no
%global         __requires_exclude_from ^/opt/aiops-monitor/.*$
%global         __provides_exclude_from ^/opt/aiops-monitor/.*$

Source0:        payload.tar.gz

%description
AI-Ops Monitor is a self-hosted monitoring and AI-tuning dashboard for
PostgreSQL (with Patroni HA), Oracle, Redis, MongoDB, and Cassandra. It
bundles the FastAPI dashboard (uvicorn, FastAPI, paramiko, oracledb,
pymongo, redis, psutil), the SQL Tuning Advisor at /exec-analyzer.html
(LLM-backed via Ollama), a full Patroni HA cluster definition (6 PG +
2 HAProxy nodes via Vagrant + VirtualBox), and a pre-installed Python
virtualenv so the package runs out of the box on any RHEL/CentOS/Rocky/
Fedora host with no pip install needed.

After install:
  systemctl enable --now aiops-monitor
  http://<host>:5050/hub.html

%prep
%setup -q -n payload

%build
# Nothing to compile — pure Python + static files.

%install
rm -rf %{buildroot}
mkdir -p %{buildroot}/opt
mkdir -p %{buildroot}/etc
mkdir -p %{buildroot}/usr/lib/systemd/system
mkdir -p %{buildroot}/usr/bin
mkdir -p %{buildroot}/var/log/aiops-monitor

cp -a opt/aiops-monitor %{buildroot}/opt/aiops-monitor
cp -a etc/aiops-monitor %{buildroot}/etc/aiops-monitor
cp -a usr/lib/systemd/system/. %{buildroot}/usr/lib/systemd/system/

cat > %{buildroot}/usr/bin/aiops-monitor-ctl <<'SH'
#!/bin/bash
case "$1" in
  start)   sudo systemctl start   aiops-monitor ;;
  stop)    sudo systemctl stop    aiops-monitor ;;
  restart) sudo systemctl restart aiops-monitor ;;
  status)  sudo systemctl status  aiops-monitor ;;
  enable)  sudo systemctl enable  --now aiops-monitor ;;
  logs)    sudo tail -f /var/log/aiops-monitor/aiops-monitor.log ;;
  *)       echo "Usage: aiops-monitor-ctl {start|stop|restart|status|enable|logs}"; exit 1 ;;
esac
SH
chmod 755 %{buildroot}/usr/bin/aiops-monitor-ctl

%pre
getent group aiops >/dev/null || groupadd -r aiops
getent passwd aiops >/dev/null || useradd -r -g aiops -d /opt/aiops-monitor -s /sbin/nologin -c "AI-Ops Monitor service account" aiops

%post
chmod -R a+rX /opt/aiops-monitor
echo ">>> Building Python virtualenv (this takes a minute)..."

# Ensure a working Linux Python virtualenv is present at /opt/aiops-monitor/venv.
# The RPM does NOT ship a prebuilt venv because cross-platform wheels (.so files)
# are not portable between Linux and macOS, and even on Linux some wheels use
# CPU features (SVE/SVE2) that are stripped on emulated/virtualized hosts.
# We either rebuild a shipped-but-incompatible venv, or create one from scratch.
VENV_NEEDED=1
if [ -x /opt/aiops-monitor/venv/bin/python ]; then
  VENV_PY=/opt/aiops-monitor/venv/bin/python
  if $VENV_PY -c "import sys; sys.exit(0 if sys.platform.startswith('linux') else 1)" 2>/dev/null; then
    if find /opt/aiops-monitor/venv -name '*.cpython-*-linux-gnu.so' -print -quit 2>/dev/null | grep -q .; then
      VENV_NEEDED=0
    fi
  fi
fi
if [ "$VENV_NEEDED" = "1" ]; then
  if [ -d /opt/aiops-monitor/venv ]; then
    mv /opt/aiops-monitor/venv /opt/aiops-monitor/venv.incompatible
    echo ">>> Moved incompatible venv to /opt/aiops-monitor/venv.incompatible"
  fi
  echo ">>> Creating fresh Python venv for $(uname -m) Linux..."
  python3 -m venv /opt/aiops-monitor/venv
  /opt/aiops-monitor/venv/bin/pip install --quiet --upgrade pip
  /opt/aiops-monitor/venv/bin/pip install --quiet -r /opt/aiops-monitor/requirements.txt
  echo ">>> venv created at /opt/aiops-monitor/venv"
fi

touch /var/log/aiops-monitor/aiops-monitor.log
chown -R aiops:aiops /var/log/aiops-monitor
cat <<'MSG'

━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━
 AI-Ops Monitor installed.

 To start the dashboard:
   sudo aiops-monitor-ctl enable
   # or: sudo systemctl enable --now aiops-monitor

 Then open in your browser:
   http://<this-host>:5050/hub.html

 To bring up the bundled Patroni HA cluster (needs Vagrant + VirtualBox):
   sudo aiops-patroni-up

 Logs:
   sudo aiops-monitor-ctl logs
━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━
━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━
MSG

%preun
if [ $1 -eq 0 ]; then
  systemctl stop aiops-monitor >/dev/null 2>&1 || true
  systemctl disable aiops-monitor >/dev/null 2>&1 || true
fi

%postun
if [ $1 -eq 0 ]; then
  rm -f /var/log/aiops-monitor/aiops-monitor.log
fi

%files
%defattr(-,root,root,0755)
/opt/aiops-monitor
%defattr(644,root,root)
/etc/aiops-monitor/aiops-monitor.conf
%defattr(644,root,root)
/usr/lib/systemd/system/aiops-monitor.service
%defattr(755,root,root)
/usr/bin/aiops-monitor-ctl
%attr(0755,root,root) /opt/aiops-monitor/bin/aiops-monitor
%attr(0755,root,root) /opt/aiops-monitor/bin/aiops-patroni-up
%attr(0755,root,root) /opt/aiops-monitor/bin/aiops-patroni-down
%dir %attr(0755,root,root) /var/log/aiops-monitor
%ghost /var/log/aiops-monitor/aiops-monitor.log

%changelog
* Fri Aug 15 2026 Jeyaram Packiaraj <jey@example.com> - 1.0.0-1
- Initial RPM release: dashboard + Patroni cluster bundle + venv
