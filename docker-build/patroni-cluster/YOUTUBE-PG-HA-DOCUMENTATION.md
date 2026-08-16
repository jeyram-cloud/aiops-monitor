# Patroni HA PostgreSQL — Public-Forum Presentation

> Based on **"High Availability PostgreSQL with Patroni – Full Setup Tutorial"** by **Techno Tim**
> Video: https://www.youtube.com/watch?v=RHwglGf_z40
> Original written guide: https://technotim.live/posts/postgresql-high-availability/
> Published: Dec 7, 2024 — Updated Jan 7, 2026

This document walks through the entire 1-hour tutorial in a structured,
presenter-friendly format. Use it as the script for your public-forum talk.

---

## 0. One-slide overview

> A "production-ready PostgreSQL cluster that stays online even when a node
> goes down" is built from **5 components**:
>
> 1. **PostgreSQL** — the database itself
> 2. **etcd** — a small distributed key-value store (the DCS, or *Distributed Configuration Store*) where Patroni stores which node is the leader
> 3. **Patroni** — a daemon that turns 3+ PostgreSQL instances into an auto-failing cluster
> 4. **HAProxy** — a TCP load balancer that routes writes to the current leader and reads to replicas
> 5. **Keepalived** — runs VRRP between 2+ HAProxy nodes and exposes a single **Virtual IP (VIP)** to clients
>
> Together they give you:
> - **Automatic failover** in ~30 seconds
> - **Transparent read/write splitting**
> - **One stable connection endpoint** (the VIP) — apps never need to know which node is leader

---

## 1. The 5 components and what each one actually does

### 1.1 PostgreSQL (the database)
- The actual data storage. Streaming replication moves WAL from primary → replicas.
- In this tutorial: **3 PostgreSQL 17 nodes** (`postgresql-01`, `postgresql-02`, `postgresql-03`) at `192.168.60.103–105`.
- We'll let **Patroni** start/stop the `postgresql` systemd unit (we **disable** the OS service).

### 1.2 etcd (the DCS — Distributed Configuration Store)
- A lightweight, distributed, strongly-consistent key-value store.
- Patroni uses it for **leader election**: whoever wins `etcd lock /service/postgresql-cluster/leader` becomes the primary.
- **3 etcd members** (same 3 nodes as PostgreSQL — saves VMs).
- Requires **3 members minimum** for quorum — you can survive 1 failure.

### 1.3 Patroni (the brain)
- Python daemon. Owns the PostgreSQL lifecycle (`pg_ctl`, `pg_rewind`, `promote`).
- Talks to etcd to publish cluster state and acquire leadership.
- Talks to PostgreSQL via the local Unix socket + `psql`.
- Exposes a **REST API on :8008** with `/primary`, `/replica`, `/cluster`, `/health` endpoints — that is what HAProxy health-checks.

### 1.4 HAProxy (the load balancer)
- Layer-4 TCP proxy. **It does not understand SQL** — it just forwards bytes.
- Uses the **Patroni REST API** to know which node is primary vs replica.
- One HAProxy per LB node. **3 HAProxy instances** here at `.100`, `.101`, `.102`.

### 1.5 Keepalived (the floating IP)
- VRRP-based daemon. Multiple nodes share an election for ownership of a **VIP** (`192.168.60.110` in this tutorial).
- The node that **wins** the election owns the VIP. Clients always connect to the VIP.
- When HAProxy dies, Keepalived moves the VIP to a peer — **clients never notice**.

---

## 2. The cluster topology

```
                ┌─────────────────────────────┐
   client ───►  │ VIP 192.168.60.110 (floating)│
                └──────────┬──────────────┬───┘
                           │              │
                ┌──────────▼──┐    ┌──────▼────────┐
                │  haproxy-01 │    │  haproxy-02   │   (haproxy-03 standby)
                │  .100       │    │  .101         │
                │  HAProxy:5432   HAProxy:5432   │
                └──┬────────┬─┘    └─┬────────┬───┘
                   │        │        │        │
                   │  Patroni REST /primary, /replica (port 8008)
                   │        │        │        │
       ┌───────────▼─┐  ┌──▼────┐  ┌─▼───────▼──┐
       │ postgresql-01│  │ ...02 │  │ postgresql-03│
       │  .103  LEADER│  │       │  │             │
       │     Patroni  │  │Patroni│  │   Patroni   │
       │     PG 5432  │  │PG5432 │  │   PG 5432   │
       └──────┬───────┘  └───┬───┘  └──────┬──────┘
              │              │             │
              ▼              ▼             ▼
                  ┌────────────────────┐
                  │  etcd (3 members)  │
                  │  on the same 3 PG  │
                  │  nodes, port 2379  │
                  └────────────────────┘
```

> **Key insight:** each PostgreSQL node **also runs etcd**. This is intentional — etcd is small (≈50 MB RAM) and co-locating it saves 3 extra VMs. In a strict prod setup you'd put etcd on dedicated nodes.

---

## 3. Walkthrough with timings (matches the YouTube chapters)

| Time   | Section                          | What you'll see on screen |
| ------ | -------------------------------- | ------------------------- |
| 00:00  | Intro                            | "set up a self-hosted production-ready HA PG cluster" |
| 01:17  | Components of a HA Postgres Cluster | The 5 pieces explained |
| 02:18  | **etcd's role**                  | Quorum, leader key |
| 02:41  | **Patroni's role**               | Owns PG lifecycle |
| 03:51  | **HAProxy's role**               | Routes TCP using Patroni REST |
| 05:22  | **Keepalived's role**            | Floating VIP |
| 06:24  | Documentation pointer            | The written guide |
| 06:33  | Requirements                     | 3 PG nodes + 3 LB nodes |
| 08:06  | Automation question              | "Why not Ansible?" — answer: learn by doing |
| 08:51  | **Installing PostgreSQL**        | `apt install postgresql postgresql-contrib` |
| 09:53  | **Install etcd**                 | wget tarball, `mv etcd* /usr/local/bin/` |
| 12:47  | **etcd Certificates**            | Self-signed CA + per-node certs |
| 18:01  | **Configuring etcd**             | `/etc/etcd/etcd.env` with TLS |
| 22:58  | **Starting etcd**                | `systemctl start etcd` |
| 23:20  | **Verifying etcd cluster**       | `etcdctl endpoint health` |
| 25:29  | Configuring Postgres & Patroni   | Switch context |
| 25:51  | **Postgres Certificates**        | Self-signed cert in `/var/lib/postgresql/ssl` |
| 27:53  | **Certificate ACLs**             | `setfacl -m u:postgres:r` on etcd certs |
| 28:48  | **Installing Patroni**           | `apt install -y patroni` |
| 29:05  | **Configuring Patroni**          | 3 nearly-identical `config.yml` files |
| 34:00  | **Patroni Certificates**         | Concatenate crt+key → `.pem` |
| 34:44  | **Starting Patroni**             | First node bootstraps as leader |
| 35:49  | Reconfiguring etcd Cluster       | Change `state=new` → `state=existing` |
| 36:38  | **Verifying Cluster with Patroni** | `curl -k https://...:8008/primary` |
| 37:18  | **Installing HAProxy**           | `apt -y install haproxy` |
| 38:08  | **Configuring HAProxy**          | TCP backend with `/primary` httpchk |
| 40:43  | **Starting HAProxy**             | `systemctl reload haproxy` |
| 41:15  | **Installing keepalived**        | `apt install keepalived -y` |
| 41:46  | **Configuring keepalived**       | VRRP script + 3 peers |
| 45:59  | **Starting keepalived**          | VIP appears on master |
| 46:29  | Verifying keepalived             | `ping 192.168.60.110` |
| 46:43  | Connecting with PGAdmin          | Client demo |
| 48:06  | **Creating Data in HA Cluster**  | `nintendo_characters` table |
| 48:54  | **Testing HA: kill a Postgres node** | Watch Patroni re-elect |
| 50:38  | **Testing HA: kill HAProxy & keepalived nodes** | Watch VIP move |
| 51:50  | **Testing HA: bring nodes back up** | Verify replication catches up |
| 53:58  | Outro                            | More HA content coming |

---

## 4. Step-by-step build

### 4.1 Install PostgreSQL 17 on all 3 DB nodes

```bash
sudo apt update
sudo apt install -y postgresql-common
sudo /usr/share/postgresql-common/pgdg/apt.postgresql.org.sh

sudo apt update
sudo apt install -y postgresql postgresql-contrib
```

> Stop and disable the OS service so Patroni can manage the data dir:
>
> ```bash
> sudo systemctl stop postgresql
> sudo systemctl disable postgresql
> ```

---

### 4.2 Install etcd on all 3 DB nodes

```bash
sudo apt-get install -y wget curl
wget https://github.com/etcd-io/etcd/releases/download/v3.5.17/etcd-v3.5.17-linux-amd64.tar.gz
tar xvf etcd-v3.5.17-linux-amd64.tar.gz
mv etcd-v3.5.17-linux-amd64 etcd
sudo mv etcd/etcd* /usr/local/bin/
etcd --version
etcdctl version
```

> Expected output:
> ```
> etcd Version: 3.5.17
> Git SHA: 507c0de
> Go Version: go1.22.9
> ```

Create the etcd system user and dirs:
```bash
sudo useradd --system --home /var/lib/etcd --shell /bin/false etcd
sudo mkdir -p /etc/etcd
sudo mkdir -p /etc/etcd/ssl
```

---

### 4.3 Generate TLS certificates for etcd

> **Why TLS?** etcd stores the cluster's leader lock. Anyone who can read or write `/service/postgresql-cluster/leader` can hijack your primary. mTLS is mandatory in production.

On **your local machine** (not the servers):

```bash
mkdir certs && cd certs

# 1) Certificate authority
openssl genrsa -out ca.key 2048
openssl req -x509 -new -nodes -key ca.key -subj "/CN=etcd-ca" -days 7300 -out ca.crt
```

For each etcd node, generate a key + csr + signed cert. **Critical:** the
`subjectAltName` (SAN) must list every IP that node will be reached at —
otherwise etcd will refuse its own cert on startup.

```bash
# For postgresql-01 (192.168.60.103)
openssl genrsa -out etcd-node1.key 2048

cat > temp.cnf <<EOF
[ req ]
distinguished_name = req_distinguished_name
req_extensions = v3_req
[ req_distinguished_name ]
[ v3_req ]
subjectAltName = @alt_names
[ alt_names ]
IP.1 = 192.168.60.103
IP.2 = 127.0.0.1
EOF

openssl req -new -key etcd-node1.key -out etcd-node1.csr \
  -subj "/C=US/ST=YourState/L=YourCity/O=YourOrg/OU=YourUnit/CN=etcd-node1" \
  -config temp.cnf

openssl x509 -req -in etcd-node1.csr -CA ca.crt -CAkey ca.key -CAcreateserial \
  -out etcd-node1.crt -days 7300 -sha256 -extensions v3_req -extfile temp.cnf

# verify SANs appear
openssl x509 -in etcd-node1.crt -text -noout | grep -A1 "Subject Alternative Name"
```

Repeat for `.104` and `.105`. Then `scp` to each node:

```bash
scp ca.crt etcd-node1.crt etcd-node1.key user@192.168.60.103:/tmp/
scp ca.crt etcd-node2.crt etcd-node2.key user@192.168.60.104:/tmp/
scp ca.crt etcd-node3.crt etcd-node3.key user@192.168.60.105:/tmp/
```

On each server, place the certs and tighten perms:

```bash
sudo mkdir -p /etc/etcd/ssl
sudo mv /tmp/etcd-node*.crt /etc/etcd/ssl/
sudo mv /tmp/etcd-node*.key /etc/etcd/ssl/
sudo mv /tmp/ca.crt           /etc/etcd/ssl/
sudo chown -R etcd:etcd /etc/etcd/
sudo chmod 600 /etc/etcd/ssl/etcd-node*.key
sudo chmod 644 /etc/etcd/ssl/etcd-node*.crt /etc/etcd/ssl/ca.crt
```

---

### 4.4 Configure etcd — `/etc/etcd/etcd.env`

**One file per node, only the per-node fields change.**

#### postgresql-01
```bash
ETCD_NAME="postgresql-01"
ETCD_DATA_DIR="/var/lib/etcd"
ETCD_INITIAL_CLUSTER="postgresql-01=https://192.168.60.103:2380,postgresql-02=https://192.168.60.104:2380,postgresql-03=https://192.168.60.105:2380"
ETCD_INITIAL_CLUSTER_STATE="new"
ETCD_INITIAL_CLUSTER_TOKEN="etcd-cluster"
ETCD_INITIAL_ADVERTISE_PEER_URLS="https://192.168.60.103:2380"
ETCD_LISTEN_PEER_URLS="https://0.0.0.0:2380"
ETCD_LISTEN_CLIENT_URLS="https://0.0.0.0:2379"
ETCD_ADVERTISE_CLIENT_URLS="https://192.168.60.103:2379"
ETCD_CLIENT_CERT_AUTH="true"
ETCD_TRUSTED_CA_FILE="/etc/etcd/ssl/ca.crt"
ETCD_CERT_FILE="/etc/etcd/ssl/etcd-node1.crt"
ETCD_KEY_FILE="/etc/etcd/ssl/etcd-node1.key"
ETCD_PEER_CLIENT_CERT_AUTH="true"
ETCD_PEER_TRUSTED_CA_FILE="/etc/etcd/ssl/ca.crt"
ETCD_PEER_CERT_FILE="/etc/etcd/ssl/etcd-node1.crt"
ETCD_PEER_KEY_FILE="/etc/etcd/ssl/etcd-node1.key"
```

> **Variable-by-variable meaning** (these 17 lines do the whole job):
>
> | Variable | Meaning |
> | --- | --- |
> | `ETCD_NAME` | Human-readable name within the cluster |
> | `ETCD_DATA_DIR` | Where WAL + snapshots live |
> | `ETCD_INITIAL_CLUSTER` | Full membership — all 3 members with peer URLs |
> | `ETCD_INITIAL_CLUSTER_STATE="new"` | Bootstrap from scratch (change to `existing` after first run) |
> | `ETCD_INITIAL_CLUSTER_TOKEN` | Shared secret — two clusters on the same network won't conflict |
> | `ETCD_INITIAL_ADVERTISE_PEER_URLS` | What I tell peers my peer URL is |
> | `ETCD_LISTEN_PEER_URLS` | What IPs/ports I bind for peer traffic |
> | `ETCD_LISTEN_CLIENT_URLS` | What IPs/ports I bind for client (Patroni) traffic |
> | `ETCD_ADVERTISE_CLIENT_URLS` | What I tell clients to use to reach me |
> | `ETCD_CLIENT_CERT_AUTH="true"` | Require mTLS for client connections |
> | `ETCD_TRUSTED_CA_FILE` | CA that signs client certs |
> | `ETCD_CERT_FILE` / `ETCD_KEY_FILE` | My server cert for client connections |
> | `ETCD_PEER_CLIENT_CERT_AUTH="true"` | Require mTLS between etcd peers |
> | `ETCD_PEER_*` | Same as above, but for peer-to-peer |

#### systemd unit — same on all 3 nodes: `/etc/systemd/system/etcd.service`

```ini
[Unit]
Description=etcd key-value store
Documentation=https://github.com/etcd-io/etcd
After=network-online.target
Wants=network-online.target

[Service]
Type=notify
WorkingDirectory=/var/lib/etcd
EnvironmentFile=/etc/etcd/etcd.env
ExecStart=/usr/local/bin/etcd
Restart=always
RestartSec=10s
LimitNOFILE=40000
User=etcd
Group=etcd

[Install]
WantedBy=multi-user.target
```

```bash
sudo mkdir -p /var/lib/etcd
sudo chown -R etcd:etcd /var/lib/etcd
sudo systemctl daemon-reload
sudo systemctl enable etcd
```

---

### 4.5 Start & verify etcd

```bash
sudo systemctl start etcd
sudo systemctl status etcd
journalctl -xeu etcd.service
```

> ⚠️ **First node will appear to hang** — it can't elect a leader until a 2nd node joins. That's expected. Start the 2nd node, then the 3rd.

Once all 3 are up:
```bash
etcdctl endpoint health
etcdctl member list
```
```
127.0.0.1:2379 is healthy: successfully committed proposal: took = 1.78ms
eb8ee14ab5150b4, started, postgresql-01, http://192.168.60.103:2380, http://192.168.60.103:2379, false
34e89b244664f02d, started, postgresql-02, http://192.168.60.104:2380, http://192.168.60.104:2379, false
8ee2a9473a41c400, started, postgresql-03, http://192.168.60.105:2380, http://192.168.60.105:2379, false
```

**After bootstrap:** change `ETCD_INITIAL_CLUSTER_STATE="new"` → `"existing"` on
all 3 nodes, then `sudo systemctl restart etcd`. This prevents the cluster
from accidentally trying to re-bootstrap.

With TLS:
```bash
sudo etcdctl \
  --endpoints=https://127.0.0.1:2379 \
  --cacert=/etc/etcd/ssl/ca.crt \
  --cert=/etc/etcd/ssl/etcd-node1.crt \
  --key=/etc/etcd/ssl/etcd-node1.key \
  endpoint status --write-out=table
```
```
+-----------------------------+------------------+---------+---------+-----------+------------+-----------+------------+--------------------+--------+
|          ENDPOINT           |        ID        | VERSION | DB SIZE | IS LEADER | IS LEARNER | RAFT TERM | RAFT INDEX | RAFT APPLIED INDEX | ERRORS |
+-----------------------------+------------------+---------+---------+-----------+------------+-----------+------------+--------------------+--------+
| https://192.168.60.103:2379 | 59afb19d7cb2565d |  3.5.17 |   20 kB |      true |      false |         2 |         12 |                 12 |        |
| https://192.168.60.104:2379 | 6338565ebcb76aa2 |  3.5.17 |   20 kB |     false |      false |         2 |         12 |                 12 |        |
| https://192.168.60.105:2379 | 9d74b3125c745c74 |  3.5.17 |   20 kB |     false |      false |         2 |         12 |                 12 |        |
```
> Exactly **one** line shows `IS LEADER = true`. That's the etcd leader (separate from the PG leader — they're chosen by separate Raft elections).

---

### 4.6 PostgreSQL TLS cert

On **each PG node**:

```bash
sudo mkdir -p /var/lib/postgresql/data
sudo mkdir -p /var/lib/postgresql/ssl
cd /var/lib/postgresql/ssl

openssl genrsa -out server.key 2048
openssl req -new -key server.key -out server.req
openssl req -x509 -key server.key -in server.req -out server.crt -days 7300
chmod 600 server.key
sudo mv server.crt server.key server.req /var/lib/postgresql/ssl
sudo chmod 600 /var/lib/postgresql/ssl/server.key
sudo chmod 644 /var/lib/postgresql/ssl/server.crt
sudo chmod 600 /var/lib/postgresql/ssl/server.req
sudo chown postgres:postgres /var/lib/postgresql/data
sudo chown postgres:postgres /var/lib/postgresql/ssl/server.*
```

Then `scp` the cert from node to the other two, place in `/var/lib/postgresql/ssl` with the same perms.

---

### 4.7 ACLs — let postgres read etcd's certs

> Patroni (running as `postgres`) must be able to read the etcd client certs.

```bash
sudo apt install -y acl
sudo setfacl -m u:postgres:r /etc/etcd/ssl/ca.crt
sudo setfacl -m u:postgres:r /etc/etcd/ssl/etcd-node1.crt   # on node1
sudo setfacl -m u:postgres:r /etc/etcd/ssl/etcd-node1.key   # on node1
# … repeat for node2, node3 with their own cert filenames
```

---

### 4.8 Install Patroni

```bash
sudo apt install -y patroni
sudo mkdir -p /etc/patroni/
```

---

### 4.9 Configure Patroni — `/etc/patroni/config.yml`

**Three nearly-identical files** — only the per-node fields change.

```yaml
scope: postgresql-cluster
namespace: /service/
name: postgresql-01  # node-specific

etcd3:
  hosts: 192.168.60.103:2379,192.168.60.104:2379,192.168.60.105:2379
  protocol: https
  cacert: /etc/etcd/ssl/ca.crt
  cert:   /etc/etcd/ssl/etcd-node1.crt   # node-specific
  key:    /etc/etcd/ssl/etcd-node1.key   # node-specific

restapi:
  listen: 0.0.0.0:8008
  connect_address: 192.168.60.103:8008   # node-specific
  certfile: /var/lib/postgresql/ssl/server.pem

bootstrap:
  dcs:
    ttl: 30
    loop_wait: 10
    retry_timeout: 10
    maximum_lag_on_failover: 1048576     # bytes — don't failover to a replica >1MB behind
    postgresql:
        parameters:
            ssl: 'on'
            ssl_cert_file: /var/lib/postgresql/ssl/server.crt
            ssl_key_file:  /var/lib/postgresql/ssl/server.key
        pg_hba:
        - hostssl replication replicator 127.0.0.1/32 md5
        - hostssl replication replicator 192.168.60.103/32 md5
        - hostssl replication replicator 192.168.60.104/32 md5
        - hostssl replication replicator 192.168.60.105/32 md5
        - hostssl all all 127.0.0.1/32 md5
        - hostssl all all 0.0.0.0/0 md5
  initdb:
    - encoding: UTF8
    - data-checksums                    # detect silent corruption

postgresql:
  listen: 0.0.0.0:5432
  connect_address: 192.168.60.103:5432  # node-specific
  data_dir: /var/lib/postgresql/data
  bin_dir:  /usr/lib/postgresql/17/bin  # match your PG version
  authentication:
    superuser:
      username: postgres
      password: "cnV2abjbDpbh64e12987wR4mj5kQ3456Y0Qf"   # CHANGE THIS
    replication:
      username: replicator
      password: "sad9a23jga8jsuedrwtsskj74567suiuwe23"   # CHANGE THIS
  parameters:
    max_connections: 100
    shared_buffers: 256MB

tags:
  nofailover: false
  noloadbalance: false
  clonefrom: false
```

> **Parameter-by-parameter** (the things the audience will ask about):
>
> | Key | Meaning |
> | --- | --- |
> | `scope` | Cluster name — all 3 nodes share this. Patroni keys live under `/service/<scope>/`. |
> | `namespace` | DCS namespace. Patroni's keys go under `/service/postgresql-cluster/`. |
> | `name` | This node's name (must be **unique within the scope**). |
> | `etcd3.hosts` | Comma-separated `host:port` list of every etcd member. |
> | `etcd3.protocol: https` | Use TLS. Patroni speaks etcd v3. |
> | `etcd3.cacert / cert / key` | mTLS identity for this Patroni ↔ etcd connection. |
> | `restapi.listen` | Bind Patroni's REST API on all interfaces. |
> | `restapi.connect_address` | What other nodes (HAProxy) use to call this REST API. |
> | `restapi.certfile` | TLS cert for the REST API itself (used by `https://...`). |
> | `bootstrap.dcs.ttl` | Leader-key TTL in seconds — if not renewed, leadership expires. |
> | `bootstrap.dcs.loop_wait` | How often each Patroni polls etcd and runs its loop. |
> | `bootstrap.dcs.retry_timeout` | Time to keep retrying an action (promote/replicate) before giving up. |
> | `bootstrap.dcs.maximum_lag_on_failover` | Bytes of allowed replication lag before failover is blocked. |
> | `bootstrap.dcs.postgresql.parameters.ssl` | `on` — clients must use SSL. |
> | `bootstrap.dcs.postgresql.parameters.ssl_cert_file / ssl_key_file` | Where the server cert & key live. |
> | `bootstrap.dcs.postgresql.pg_hba` | Access rules. Here: replication uses `replicator`/`md5`, everything else requires SSL + md5. |
> | `bootstrap.initdb` | Flags passed to `initdb`. `data-checksums` = enable page checksums (catches bit-rot). |
> | `postgresql.listen` | PG bind address. |
> | `postgresql.connect_address` | What other nodes use to reach this PG (replication uses this). |
> | `postgresql.data_dir` | PG data directory. **Must match** where Patroni expects it. |
> | `postgresql.bin_dir` | Where `pg_ctl`, `initdb`, `pg_rewind` etc. live (per PG version). |
> | `postgresql.authentication.superuser` | Local DB superuser — Patroni uses this to bootstrap and run `pg_rewind`. |
> | `postgresql.authentication.replication` | The role used for streaming replication. |
> | `postgresql.parameters.max_connections` | Cap per-node. |
> | `postgresql.parameters.shared_buffers` | PG's own cache. ~25% of RAM is a typical starting point. |
> | `tags.nofailover: false` | Allow this node to become leader. |
> | `tags.noloadbalance: false` | Allow HAProxy to route reads here. |
> | `tags.clonefrom: false` | Disallow `patronictl clone` from this node. |

#### Build the Patroni TLS cert (.pem)

The `restapi.certfile` is `.pem` (cert + key in one file):
```bash
sudo sh -c 'cat /var/lib/postgresql/ssl/server.crt /var/lib/postgresql/ssl/server.key > /var/lib/postgresql/ssl/server.pem'
sudo chown postgres:postgres /var/lib/postgresql/ssl/server.pem
sudo chmod 600 /var/lib/postgresql/ssl/server.pem
```

---

### 4.10 Start Patroni

```bash
sudo systemctl restart patroni
journalctl -u patroni -f
```

> Look for:
> ```
> INFO: no action. I am (postgresql-01), the leader with the lock
> ```
> on the first node, and
> ```
> INFO: Lock owner: postgresql-01; I am postgresql-02
> INFO: bootstrap from leader 'postgresql-01' in progress
> ```
> on the others. The leader-elect bootstraps the cluster; the others
> `pg_basebackup` from it.

---

### 4.11 Verify

```bash
curl -k https://192.168.60.103:8008/primary   # → postgresql-01
curl -k https://192.168.60.104:8008/primary   # → postgresql-01
curl -k https://192.168.60.105:8008/primary   # → postgresql-01
```
> All three return the **same leader name** — that's how you know Patroni is healthy.

---

## 5. Install & configure HAProxy

```bash
sudo apt -y install haproxy
sudo nano /etc/haproxy/haproxy.cfg
```

Same config on all 3 haproxy nodes:
```
frontend postgres_frontend
    bind *:5432
    mode tcp
    default_backend postgres_backend

backend postgres_backend
    mode tcp
    option tcp-check
    option httpchk GET /primary            # ← Patroni REST endpoint
    http-check expect status 200           # ← 200 OK == I'm the primary
    timeout connect 5s
    timeout client 30s
    timeout server 30s
    server postgresql-01 192.168.60.103:5432 port 8008 check check-ssl verify none
    server postgresql-02 192.168.60.104:5432 port 8008 check check-ssl verify none
    server postgresql-03 192.168.60.105:5432 port 8008 check check-ssl verify none
```

| Setting | Meaning |
| --- | --- |
| `bind *:5432` | Listen on the PG port. HAProxy acts as a transparent TCP proxy. |
| `mode tcp` | Layer 4 only — no SQL parsing. |
| `option httpchk GET /primary` | Health-check is HTTP to Patroni (port 8008), **not** a Postgres ping. |
| `http-check expect status 200` | Only the current primary returns 200 — failover is automatic. |
| `server … port 8008 check check-ssl verify none` | Check the Patroni REST API on 8008 with TLS (don't validate the cert). |

```bash
sudo systemctl reload haproxy
sudo tail -f /var/log/syslog | grep haproxy
```

---

## 6. Install & configure Keepalived

```bash
sudo apt update
sudo apt install keepalived -y
```

#### `/etc/keepalived/keepalived.conf` — three peer files, only `state` + `priority` differ

```nginx
global_defs {
    enable_script_security
    script_user keepalived_script
}

vrrp_script check_haproxy {
    script "/etc/keepalived/check_haproxy.sh"
    interval 2
    fall 3
    rise 2
}

vrrp_instance VI_1 {
    state MASTER            # BACKUP on haproxy-02/03
    interface eth0          # ← UPDATE PER NODE
    virtual_router_id 51
    priority 100            # 90 on haproxy-02, 80 on haproxy-03
    advert_int 1
    authentication {
        auth_type PASS
        auth_pass tDHjh7by   # CHANGE
    }
    virtual_ipaddress {
        192.168.60.110        # the VIP
    }
    track_script {
        check_haproxy
    }
}
```

#### `/etc/keepalived/check_haproxy.sh` (same on all 3)
```bash
#!/bin/bash
PORT=5432
if ! pidof haproxy > /dev/null; then
    echo "HAProxy is not running"
    exit 1
fi
if ! ss -ltn | grep -q ":${PORT}"; then
    echo "HAProxy is not listening on port ${PORT}"
    exit 2
fi
exit 0
```
```bash
sudo useradd -r -s /bin/false keepalived_script
sudo chmod +x /etc/keepalived/check_haproxy.sh
sudo chown keepalived_script:keepalived_script /etc/keepalived/check_haproxy.sh
sudo chmod 700 /etc/keepalived/check_haproxy.sh
```

#### Start it
```bash
sudo systemctl restart keepalived
sudo journalctl -u keepalived -f
ping 192.168.60.110    # should now reply
```

> **Parameter-by-parameter:**
>
> | Key | Meaning |
> | --- | --- |
> | `enable_script_security` | Refuse to run `track_script` if permissions are loose. |
> | `script_user keepalived_script` | Run the health check as this unprivileged user. |
> | `vrrp_script check_haproxy` | A named health check. |
> | `interval 2` | Run every 2s. |
> | `fall 3` | Mark this node's HAProxy down after 3 consecutive failures. |
> | `rise 2` | Mark it up after 2 successes. |
> | `vrrp_instance VI_1` | A VRRP election group. |
> | `state MASTER/BACKUP` | Hint for election. Higher priority wins. |
> | `interface eth0` | NIC that holds the VIP. **Update per node.** |
> | `virtual_router_id 51` | Must be identical across all peers. |
> | `priority 100/90/80` | Higher wins the election. |
> | `advert_int 1` | Send VRRP adverts every 1s. |
> | `auth_pass` | Shared VRRP password. |
> | `virtual_ipaddress` | The VIP. |
> | `track_script check_haproxy` | Subtract priority if HAProxy is unhealthy. |

---

## 7. Connecting with PGAdmin & creating data

Open PGAdmin (https://www.pgadmin.org/), connect to **VIP `192.168.60.110`** port `5432` with user `postgres` and the superuser password.

Create a demo table:
```sql
CREATE TABLE nintendo_characters (
    character_id SERIAL PRIMARY KEY,
    name VARCHAR(50) NOT NULL,
    game_series VARCHAR(50),
    debut_year INT,
    description TEXT,
    is_playable BOOLEAN DEFAULT TRUE
);

INSERT INTO nintendo_characters (name, game_series, debut_year, description, is_playable)
VALUES
    ('Mario',         'Super Mario',          1981, 'The iconic plumber and hero of the Mushroom Kingdom.', TRUE),
    ('Link',          'The Legend of Zelda',  1986, 'A courageous hero tasked with saving Hyrule.',        TRUE),
    ('Samus Aran',    'Metroid',              1986, 'A bounty hunter equipped with a powerful Power Suit.', TRUE),
    ('Donkey Kong',   'Donkey Kong',          1981, 'A powerful gorilla and protector of the jungle.',      TRUE),
    ('Princess Zelda','The Legend of Zelda',  1986, 'The princess of Hyrule and possessor of the Triforce of Wisdom.', FALSE),
    ('Bowser',        'Super Mario',          1985, 'The King of the Koopas and Marios arch-nemesis.',      FALSE),
    ('Kirby',         'Kirby',                1992, 'A pink puffball with the ability to inhale enemies and copy their powers.', TRUE),
    ('Pikachu',       'Pokémon',              1996, 'An Electric-type Pokémon and mascot of the Pokémon series.', TRUE),
    ('Fox McCloud',   'Star Fox',             1993, 'A skilled pilot and leader of the Star Fox team.',     TRUE),
    ('Captain Falcon','F-Zero',               1990, 'A bounty hunter and expert racer known for his Falcon Punch.', TRUE);

SELECT * FROM nintendo_characters;
```

```sql
-- Add more characters
INSERT INTO nintendo_characters (name, game_series, debut_year, description, is_playable)
VALUES
    ('Yoshi',         'Super Mario',        1990, 'A friendly green dinosaur and Marios trusted companion.', TRUE),
    ('Luigi',         'Super Mario',        1983, 'Marios younger brother and a skilled ghost hunter.',     TRUE),
    ('King Dedede',   'Kirby',              1992, 'The self-proclaimed king of Dream Land and occasional ally of Kirby.', TRUE),
    ('Meta Knight',   'Kirby',              1993, 'A mysterious swordsman who often challenges Kirby.',     TRUE),
    ('Marth',         'Fire Emblem',        1990, 'A legendary hero and prince from the Fire Emblem series.', TRUE),
    ('Ness',          'EarthBound',         1994, 'A young boy with psychic powers and a bat-wielding hero.', TRUE),
    ('Jigglypuff',    'Pokémon',            1996, 'A Balloon Pokémon known for its singing abilities.',     TRUE),
    ('Villager',      'Animal Crossing',    2001, 'A customizable character from the Animal Crossing series.', TRUE),
    ('Isabelle',      'Animal Crossing',    2012, 'A cheerful assistant who helps manage your town.',       TRUE),
    ('Ganondorf',     'The Legend of Zelda',1998, 'The King of Evil and nemesis of Link.',                  TRUE);
```

---

## 8. Testing HA — the live demo

### 8.1 Take down a Postgres node
```bash
sudo systemctl stop patroni   # on postgresql-01
```
Watch Patroni on the other two nodes elect a new leader in ~30s. `pg_hba` only allowed `hostssl`, so reconnections auto-reconnect via SSL to the new primary.

### 8.2 Take down HAProxy / keepalived
```bash
sudo systemctl stop haproxy    # on haproxy-01
```
Keepalived's `check_haproxy` fails → VIP moves to haproxy-02. `ping 192.168.60.110` keeps working from clients.

### 8.3 Bring nodes back up
```bash
sudo systemctl start patroni   # old leader rejoins as replica via pg_rewind
sudo systemctl start haproxy   # VIP may move back to it (priority)
sudo systemctl start keepalived
```

The original leader runs `pg_rewind` against the new primary and joins as a replica — **no manual re-init needed**.

---

## 9. Troubleshooting — copy-paste reset

If everything is wedged, wipe and start over (cert files survive):

```bash
sudo systemctl stop patroni
sudo systemctl stop etcd
sudo rm -rf /var/lib/etcd/
sudo rm -rf /var/lib/postgresql/data/
sudo mkdir -p /var/lib/postgresql/data
sudo mkdir -p /var/lib/etcd/
sudo chown etcd:etcd /var/lib/etcd/
sudo setfacl -m u:postgres:r /etc/etcd/ssl/ca.crt
sudo setfacl -m u:postgres:r /etc/etcd/ssl/etcd-node*
sudo systemctl start etcd
sudo systemctl start patroni
```

Common gotchas Techno Tim flags in the video:

| Symptom | Likely cause |
| --- | --- |
| First `etcd` start hangs for ~30s | Normal — waiting for the 2nd member |
| `etcdctl endpoint health` returns "no help topic" | TLS misconfig — cert SAN missing the IP |
| Patroni crashes with `system ID mismatch` | Old data dir with a different PG `system_id`. Wipe `/var/lib/postgresql/data` and restart. |
| `curl ... /primary` returns 000 / connection refused | Patroni REST hasn't bound yet — wait 5s |
| HAProxy logs "all backends down" | Patroni cert path wrong (`server.pem` vs `.crt`/`.key`) |
| VIP doesn't ping | Wrong `interface` in keepalived.conf — try `ens5`/`eth1`/`enp0s8` instead of `eth0` |

---

## 10. Live demo script (15 minutes)

1. **Cluster health.** From your laptop: `curl -k https://192.168.60.103:8008/cluster | jq .`
2. **Leader.** `curl -k https://192.168.60.103:8008/primary` (and from .104, .105 — same answer).
3. **Ping the VIP.** `ping 192.168.60.110`. Note it's currently on haproxy-01.
4. **PGAdmin connect.** Connect to the VIP, run `SELECT pg_is_in_recovery(), inet_server_addr();` — should be `f` and `192.168.60.103`.
5. **Data.** Show the `nintendo_characters` table.
6. **Failover PG.** `ssh postgresql-01 'sudo systemctl stop patroni'`. Wait ~30s. From PGAdmin, hit refresh: `pg_is_in_recovery()` flips to `t` on .103 (and `f` on whichever became new leader).
7. **Failover LB.** `ssh haproxy-01 'sudo systemctl stop haproxy'`. `ping 192.168.60.110` keeps replying — VIP now on haproxy-02.
8. **Recover.** `ssh postgresql-01 'sudo systemctl start patroni'`. Watch `journalctl -u patroni -f` — the node rejoins as a replica via `pg_rewind`.
9. **Reset.** Re-run the troubleshooting commands on postgresql-01 to demonstrate idempotency.

---

## 11. Mental model cheat sheet

| Layer | Job | Talks to | Talks via | Failure → |
| --- | --- | --- | --- | --- |
| **PostgreSQL** | Store data | Replicas (WAL) | Streaming replication | Patroni promotes a replica |
| **etcd** | Single source of truth for "who is leader" | Patroni (clients), etcd peers (peers) | mTLS :2379 / :2380 | Patroni can't elect a leader; **but PG keeps serving** |
| **Patroni** | Decide who leads; start/stop PG | etcd + PG | Python sockets + REST | If majority of Patroni nodes die, the cluster freezes on the last good leader |
| **HAProxy** | Forward TCP, decide which PG node | Patroni REST | HTTP/8008 (healthchk), TCP/5432 (data) | VIP moves via Keepalived |
| **Keepalived** | Decide which HAProxy owns the VIP | Each other (VRRP) | Multicast/unicast :112 | If both peers die, **clients lose connectivity** until at least one comes back |

> **Why this design works even with failure:**
> - Lose 1 PG node → Patroni re-elects in ~30s. Survives.
> - Lose 1 etcd node → 2/3 quorum intact. Survives.
> - Lose 1 HAProxy → VIP moves to another. Survives.
> - Lose 1 of everything simultaneously → still survives (as long as the remaining nodes form a quorum for each layer).
>
> **You need at minimum:**
> - 2 of 3 PG nodes running
> - 2 of 3 etcd nodes running
> - 1 of 3 HAProxy nodes running (with VIP on it)

---

## 12. Demo scenarios cookbook — 8 scripted HA stories

> Each scenario is a **self-contained story**: the *setup* (initial
> cluster state), the *action* (what you do on stage), the *expected
> observation* (what the audience sees in 5–60 seconds), and the
> *interpretation* (why this proves HA).

---

### Scenario 1 — Scheduled maintenance (graceful leader switch)

> *"A DBA needs to upgrade the OS on the primary. With Patroni this is a one-line command — clients see at most a few hundred milliseconds of reconnect."*

**Setup:** current leader is `postgresql-01`. All 3 etcd + 3 haproxy healthy; VIP on haproxy-01.

**Action:**
```bash
sudo patronictl -c /etc/patroni/config.yml failover --candidate postgresql-02 --force
```

**Expected (3–8 seconds):**
1. `postgresql-01` flips from Leader → replica.
2. `postgresql-02` flips from replica → Leader.
3. Existing psql sessions reconnect with no data loss.

**Interpretation:** the DCS lock is moved with `pg_ctl promote` on the candidate. No race, no quorum wait, no `ttl` countdown. **Real-world rule:** if a human is in the loop, *always* use `patronictl failover`, never `systemctl stop patroni`.

---

### Scenario 2 — Leader crashes hard (unplanned failover)

> *"It's 2 AM. The primary's kernel panics. How long until clients are back?"*

**Action:**
```bash
ssh postgresql-01 'sudo systemctl kill -s SIGKILL patroni'
# or simulate kernel panic: echo c | sudo tee /proc/sysrq-trigger
```

**Expected (timed):**

| t (s) | Event |
| ----- | ----- |
| 0     | Leader silent. Existing sessions start failing on commit. |
| ~30   | `ttl=30` expires; DCS key `/service/postgresql-cluster/leader` freed. |
| ~32   | A replica (say `postgresql-02`) wins the etcd lock. Patroni runs `pg_ctl promote`. |
| ~35   | `postgresql-02` returns 200 on `/primary`. HAProxy's `rise 2 × 3s = 6s` marks it UP. |
| ~41   | HAProxy's `fall 3 × 3s = 9s` marks the old leader DOWN; `on-marked-down shutdown-sessions` kills lingering TCP. |
| ~42   | New client connections land on `postgresql-02`. **Total downtime: ~42 seconds.** |

**Interpretation:** every number above is tunable. The headline SLA is *"client-visible failover in <45 seconds including detection."*

---

### Scenario 3 — Replica crashes (no client impact)

**Action:**
```bash
ssh postgresql-03 'sudo systemctl stop patroni'
```

**Expected:**
- Patroni logs on other nodes: `Lock owner: postgresql-01; I am postgresql-02`.
- `patronictl list` shows `postgresql-03` as `replica (stopped)`.
- **Writes unaffected.** Reads may be slightly slower (one fewer replica).

**Interpretation:** replica loss is a no-event for clients. No quorum is involved because the DCS lock is still on the primary. This is what makes the architecture N+1 friendly.

---

### Scenario 4 — etcd loses a member (still quorum)

**Action:**
```bash
ssh postgresql-03 'sudo systemctl stop etcd'
```

**Expected:**
```
etcdctl endpoint status --cluster -w table
```
```
+-----------------------------+---------+-----------+
|          ENDPOINT           |  HEALTH | IS LEADER |
+-----------------------------+---------+-----------+
| https://192.168.60.103:2379 |   true  |   true    |
| https://192.168.60.104:2379 |   true  |   false   |
| https://192.168.60.105:2379 |  false  |     -     |
+-----------------------------+---------+-----------+
```
- `patronictl list` unchanged. PG leader still `postgresql-01`.

**Interpretation:** 2-of-3 is a quorum. Patroni keeps functioning. **This is exactly why we run 3 etcd members — not 2.**

---

### Scenario 5 — etcd loses quorum (cluster freezes, no split-brain)

> *"This is the **one** failure mode where the cluster looks broken but isn't — the primary keeps serving writes."*

**Action:**
```bash
ssh postgresql-01 'sudo systemctl stop etcd'
ssh postgresql-02 'sudo systemctl stop etcd'
```

**Expected:**
1. `etcdctl endpoint status` → "no endpoints reachable" (only postgresql-03 left, no quorum).
2. `patronictl list` shows the **same** leader. Patroni can't renew the lock but also can't fail over (no quorum to elect a new one).
3. **The PG primary keeps serving reads and writes.** Open psql from another terminal — it works.
4. After `ttl=30s`, the key technically expires but no one is allowed to take it without quorum.

**Interpretation:** **intentional.** A common anti-pattern is "panic promote on any failure." That risks split-brain: two primaries writing simultaneously. By freezing during etcd quorum loss, Patroni trades a small unavailability window for **strong consistency**. When even one of postgresql-01/02 comes back, etcd re-forms quorum and Patroni resumes.

> **Public-forum takeaway:** *"During an etcd outage, your data is still safe. You just can't change who the leader is until etcd recovers."*

---

### Scenario 6 — HAProxy dies (VIP moves, near-zero client downtime)

**Action:**
```bash
ssh haproxy-01 'sudo systemctl stop haproxy'
```

**Expected (timed):**

| t (s) | Event |
| ----- | ----- |
| 0     | haproxy-01 HAProxy killed. |
| ~6    | Keepalived `check_haproxy` falls 3 × interval 2 = 6s. haproxy-01 priority drops 110 → 90. |
| ~7    | haproxy-02 wins election, binds `192.168.60.110` via gratuitous ARP. |
| ~10   | New connections succeed; old ones broken (TCP is stateful). |

**Interpretation:** Keepalived sends gratuitous ARP so the upstream switch re-learns the VIP's new location immediately. **Total recovery: ~10 seconds.**

---

### Scenario 7 — Both HAProxies die (LB outage, DB still serving)

**Action:**
```bash
ssh haproxy-01 'sudo systemctl stop haproxy keepalived'
ssh haproxy-02 'sudo systemctl stop haproxy keepalived'
```

**Expected:**
- `ping 192.168.60.110` **fails** (no VIP owner).
- `psql -h 192.168.60.103 -p 5432 ...` **still works** — DB tier untouched.
- `patronictl list` still shows a leader.

**Interpretation:** *blast-radius demo.* When the LB tier dies, the DB tier is unaffected. Recovery = `systemctl start haproxy keepalived` on either VM.

> **Public-forum takeaway:** *"The architecture fails in layers. A load-balancer outage doesn't mean a database outage."*

---

### Scenario 8 — Read/write split demonstration (the killer demo)

> *"Show the audience that writes go to one node and reads go to many — automatically, without app code changes."*

Open 3 terminals.

**Terminal A — writes via VIP:5000 (the frontends in HAProxy's `postgres_frontend` block)**
```bash
for i in {1..5}; do
  PGPASSWORD='postgres-pass' psql -h 192.168.60.110 -p 5000 -U postgres -d postgres \
    -c "INSERT INTO scenario_demo(ts, who) VALUES (now(), 'write')" \
    -c "SELECT pg_backend_pid(), inet_server_addr();" 2>&1 | tail -2
  sleep 1
done
```
**Expected:** every row shows the **same** `inet_server_addr` (the leader's IP).

**Terminal B — reads via VIP:5001 (the frontends in HAProxy's `postgres_read_frontend` block if present)**
```bash
for i in {1..10}; do
  PGPASSWORD='postgres-pass' psql -h 192.168.60.110 -p 5001 -U postgres -d postgres \
    -c "SELECT pg_is_in_recovery(), inet_server_addr();" 2>&1 | tail -2
  sleep 1
done
```
**Expected:** `pg_is_in_recovery()` is `t` for every read; `inet_server_addr()` rotates across the 2 replicas.

**Terminal C — induce a failover mid-demo**
```bash
ssh postgresql-01 'sudo systemctl stop patroni'
```
**Expected:** Terminal A's writes briefly fail (~30s) then succeed on the new leader. Terminal B's reads keep flowing throughout.

**Interpretation:** *"This is the actual business value: developers never write `if is_write then connect_to(leader) else connect_to(random_replica)`. Patroni + HAProxy handle it. Apps just connect to the VIP."*

---

## 13. Sources & links

- 🎬 YouTube: https://www.youtube.com/watch?v=RHwglGf_z40
- 📝 Written guide: https://technotim.live/posts/postgresql-high-availability/
- 🛠️ Launchpad repo (Tim's quick-start files): https://github.com/techno-tim/launchpad
- 🐘 PostgreSQL: https://www.postgresql.org/docs/
- 🧠 Patroni: https://patroni.readthedocs.io/
- 🗝️ etcd: https://etcd.io/docs/
- ⚖️ HAProxy docs: https://www.haproxy.org/download/2.8/doc/configuration.txt
- 🔁 Keepalived docs: https://keepalived.readthedocs.io/

> **License:** original article content © Techno Tim, CC BY 4.0.
> This presentation document is a derivative summary for public-forum use.
