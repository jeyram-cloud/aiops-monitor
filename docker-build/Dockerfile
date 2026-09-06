# syntax=docker/dockerfile:1.7
# ---- Stage 1: build a Linux-native Python venv ----
FROM python:3.11-slim AS builder

ENV PIP_DISABLE_PIP_VERSION_CHECK=1 \
    PIP_NO_CACHE_DIR=1 \
    PYTHONDONTWRITEBYTECODE=1

WORKDIR /build

# Install build deps for any wheel that needs compiling (none today, but future-proof)
RUN apt-get update && apt-get install -y --no-install-recommends \
        gcc libffi-dev libssl-dev \
    && rm -rf /var/lib/apt/lists/*

COPY requirements.txt .
RUN python -m venv /opt/venv \
 && /opt/venv/bin/pip install --upgrade pip wheel \
 && /opt/venv/bin/pip install -r requirements.txt \
 && /opt/venv/bin/pip install netifaces

# ---- Stage 2: minimal runtime image ----
FROM python:3.11-slim

LABEL org.opencontainers.image.title="AI-Ops Monitor" \
      org.opencontainers.image.description="AI-assisted PostgreSQL/Oracle/Redis/Mongo/Cassandra dashboard with Patroni HA cluster toolkit" \
      org.opencontainers.image.source="https://github.com/jeyram-cloud/Patroni-setup" \
      org.opencontainers.image.licenses="MIT"

# tini for clean PID-1 signal handling; curl for HEALTHCHECK
RUN apt-get update && apt-get install -y --no-install-recommends \
        tini curl ca-certificates \
    && rm -rf /var/lib/apt/lists/* \
    && groupadd -r aiops && useradd -r -g aiops -d /opt/aiops-monitor -s /sbin/nologin aiops

WORKDIR /opt/aiops-monitor

# Copy the prebuilt Linux venv from the builder
COPY --from=builder --chown=aiops:aiops /opt/venv /opt/aiops-monitor/venv

# Copy dashboard + app + patroni-cluster + bin scripts + requirements + main.py
COPY --chown=aiops:aiops dashboard ./dashboard
COPY --chown=aiops:aiops app       ./app
COPY --chown=aiops:aiops bin       ./bin
COPY --chown=aiops:aiops main.py   ./main.py
COPY --chown=aiops:aiops requirements.txt ./requirements.txt
COPY --chown=aiops:aiops patroni-cluster ./patroni-cluster

# Bake a fallback copy of /etc/hosts so single-container `docker run` users
# (without the compose volume mount) still have a placeholder file under
# /opt/aiops-monitor/etc/hosts for the hub's IP detection.  When using
# docker-compose the file is overridden by a bind mount of the Linux host's
# real /etc/hosts at runtime.
COPY --chown=aiops:aiops etc/hosts ./etc/hosts

RUN chmod +x ./bin/aiops-monitor ./bin/aiops-patroni-up ./bin/aiops-patroni-down

ENV PATH="/opt/aiops-monitor/venv/bin:/opt/aiops-monitor/bin:$PATH" \
    PYTHONUNBUFFERED=1 \
    AIOPS_MONITOR_PORT=5050

EXPOSE 5050

USER aiops

HEALTHCHECK --interval=30s --timeout=5s --start-period=15s --retries=3 \
    CMD curl -fsS http://127.0.0.1:5050/hub.html || exit 1

ENTRYPOINT ["/usr/bin/tini", "--"]
CMD ["/opt/aiops-monitor/bin/aiops-monitor-docker"]
