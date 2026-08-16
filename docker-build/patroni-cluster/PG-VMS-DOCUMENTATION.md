# Patroni HA PostgreSQL Cluster — Presentation Guide

A step-by-step, parameter-by-parameter walkthrough of the `pgvms` project in
`/Users/jey/pgvms`. Use this as the script for your public-forum demo.

> **The cluster at a glance**
> - **6 PostgreSQL 16 nodes** (postnode1..postnode6) managed by **Patroni**
> - **3-node etcd quorum** (postnode1, postnode2, postnode3) — the DCS (Distributed Config Store) Patroni uses for leader election
> - **2 HAProxy load balancers** (haproxy1, haproxy2)
> - **Keepalived VRRP** providing a single floating VIP (`192.168.50.150`)
>   so clients always connect to "the active" HAProxy
> - Apps connect to one of two VIP ports:
>   - `5000` → current Patroni **leader** (writes)
>   - `5001` → any **replica** (reads, round-robin)

---

## 1. Project layout

```
/Users/jey/pgvms/
├── Vagrantfile                       # 8 VMs (6 DB + 2 LB), VirtualBox provider
├── README.md                         # high-level overview
├── teardown.sh                       # destroy VMs + host-only networks
├── pglab                             # main CLI: up / deploy / status / test / console
├── pglab_nodes.sh                    # per-node sub-commands (start/stop leader/replica)
└── vagrant-configs/
    ├── cluster.conf                  # SINGLE SOURCE OF TRUTH: IPs, ports, passwords
    ├── run-all.sh                    # run the 6 setup steps in order
    ├── cluster-deploy.sh             # step 1+all — full vagrant up + provisioning
    ├── common-setup.sh               # per-node deps, /etc/hosts, sysctl, SELinux
    ├── etcd-setup.sh                 # 3-member etcd cluster
    ├── pg-setup.sh                   # PostgreSQL 16 + Patroni
    ├── haproxy-setup.sh              # HAProxy config (TCP frontends + REST health checks)
    └── keepalived-setup.sh           # VRRP / VIP
```

**Why one `cluster.conf`?** Both the Vagrantfile (Ruby) and every shell
provisioner `source` the same bash file. That means IPs, hostnames, ports,
and passwords cannot drift between layers. To move the cluster to a new
subnet you edit only `cluster.conf` and run `pglab reset`.

---

## 2. cluster.conf — every variable explained

`vagrant-configs/cluster.conf`

### 2.1 Node lists

| Variable        | Value                                                          | What it means                                              |
| --------------- | -------------------------------------------------------------- | ---------------------------------------------------------- |
| `DB_NODES`      | `postnode1 postnode2 postnode3 postnode4 postnode5 postnode6`  | Names of the 6 PostgreSQL/Patroni VMs. Order matters — postnode1 is always the initial leader candidate. |
| `ETCD_NODES`    | `postnode1 postnode2 postnode3`                                | Which of the DB nodes also run etcd. Only the first 3 form the DCS quorum; running etcd on DB nodes is a deliberate trade-off to save VMs (etcd is lightweight, ~50 MB RAM each). |
| `LB_VMS`        | `haproxy1 haproxy2`                                            | The two HAProxy/Keepalived VMs (load-balancer tier).       |

### 2.2 Per-node IP / hostname

```bash
NODE_IP_postnode1="192.168.32.170"   # .170..175 = 6 nodes on 192.168.32.0/24
NODE_HOST_haproxy1="pghaproxy1"      # Vagrant VM name vs. in-guest hostname
```

- **Why a different subnet for the LBs (192.168.50.x)?** The VIP lives on
  that subnet, and separating it from the DB subnet makes the network model
  self-documenting: traffic to the VIP arrives on `192.168.50.0/24`, hits an
  HAProxy, and is forwarded to a `192.168.32.0/24` backend.

### 2.3 VIP & VRRP

| Variable                       | Value                | Meaning                                          |
| ------------------------------ | -------------------- | ------------------------------------------------ |
| `VIP_WRITE`                    | `192.168.50.150`     | Floating IP clients use to write                 |
| `VIP_READ`                     | `192.168.50.150`     | Same IP, different port (read traffic)           |
| `VIP_PORT_WRITE`               | `5000`               | Write port                                       |
| `VIP_PORT_READ`                | `5001`               | Read port                                        |
| `VIP_SUBNET_CIDR`              | `192.168.50.0/24`    | Subnet for HAProxy backends & keepalived peers   |
| `KEEPALIVED_AUTH`              | `pgcluster`          | Shared VRRP password (prevents rogue VIPs)       |
| `KEEPALIVED_ROUTER_ID`         | `51`                 | VRID — must match on both peers                  |
| `KEEPALIVED_PRIORITY_MASTER`   | `110`                | haproxy1's election weight                       |
| `KEEPALIVED_PRIORITY_BACKUP`   | `100`                | haproxy2's election weight                       |

> **Why a single VIP for both read and write?**
> Simplicity for clients. They use the same `host` parameter and only
> change the `port` between read and write connections.

### 2.4 Database credentials

```bash
PG_SUPERUSER="postgres"             PG_SUPERUSER_PASSWORD="Postgres@123"
PG_REPL_USER="replicator"           PG_REPL_PASSWORD="Replicator@123"
PG_ADMIN_USER="admin"               PG_ADMIN_PASSWORD="Admin@123"
PG_DATABASE="postgres"              PG_LISTEN_PORT="5432"
```

- `postgres / Postgres@123` — the local superuser, set via Patroni's
  `postgresql.authentication.superuser` block on every node.
- `replicator / Replicator@123` — used **only** for streaming replication
  (`host replication replicator ...` in `pg_hba.conf`).
- `admin / Admin@123` — a SUPERUSER role created by
  `patroni-post-bootstrap.sh` after the first bootstrap. Use this for day-to-day
  app connections; the `postgres` superuser is reserved for Patroni.

### 2.5 Misc

```bash
ETCD_CLUSTER_TOKEN="pgvms-etcd-cluster-token"  # identifies the etcd cluster
PATRONI_SCOPE="pg-cluster"                     # all 6 nodes share this DCS scope
PATRONI_NAMESPACE="/service/"                  # Patroni keys live under /service/pg-cluster/...
HAPROXY_STATS_USER="admin"                     # /stats page credentials
HAPROXY_STATS_PASSWORD="admin@123"
DB_SUBNET="192.168.32.0/16"                    # used in pg_hba (note: /16 for headroom)
```

---

## 3. Vagrantfile — every block

`Vagrantfile`

### 3.1 Dynamic config loading

```ruby
CLUSTER_CONF = File.join(__dir__, 'vagrant-configs', 'cluster.conf')
def bash_value(var, file = CLUSTER_CONF)
  out, _ = Open3.capture2("bash -c 'source #{file}; echo \"${#{var}}\"'")
  out.strip
end
```

Vagrant is Ruby, but all our config lives in bash. This `bash_value` helper
shells out to `bash -c "source cluster.conf; echo $VAR"` for every variable
Vagrant needs. Net effect: **one source of truth.**

### 3.2 Provider defaults

```ruby
config.vm.provider "virtualbox" do |v|
  v.memory = 16384   # 16 GB
  v.cpus = 2
end
```

- DB nodes get the full 16 GB / 2 vCPU.
- LB nodes override this later with `v.memory = 1024; v.cpus = 1` because
  HAProxy and Keepalived are tiny daemons.

### 3.3 Box & forwarded ports

```ruby
config.vm.box = "bento/almalinux-9"      # EL9 base image
config.ssh.username = "vagrant"
config.vm.network "forwarded_port", guest: 11434, host: 11434, ...   # Ollama
config.vm.network "forwarded_port", guest: 2222,  host: 2222,  ...   # SSH
config.vm.network "forwarded_port", guest: 6379,  host: 6379,  ...   # Redis
config.vm.network "forwarded_port", guest: 26379, host: 26379, ...   # Redis Sentinel
config.vm.network "forwarded_port", guest: 8080,  host: 8080,  ...   # HAProxy stats
```

`auto_correct: true` lets Vagrant remap to a free host port if a clash
happens.

### 3.4 DB node definition (the 6 postnodes)

```ruby
DB_NODES.each_with_index do |name, idx|
  is_etcd = ETCD_NODES.include?(name)
  ip = eval("NODE_IP_#{name}")

  config.vm.define name.to_sym do |target_config|
    target_config.vm.host_name = name
    target_config.vm.network "private_network", ip: ip

    # cluster.conf must already be in /tmp/ before any *_setup.sh runs.
    target_config.vm.provision :file,
      source: 'vagrant-configs/cluster.conf',
      destination: '/tmp/cluster.conf'

    # Always-on provisioners:
    target_config.vm.provision :shell, :path => 'vagrant-configs/common-setup.sh', :args => name
    # Conditional etcd:
    if is_etcd
      target_config.vm.provision :shell, :path => 'vagrant-configs/etcd-setup.sh', :args => name, run: "never"
    end
    # Manual: vagrant provision --provision-with pg-setup
    target_config.vm.provision :shell, :path => 'vagrant-configs/pg-setup.sh', :args => name, run: "never"
  end
end
```

**Important — `run: "never"`.** The Vagrantfile only runs `common-setup.sh`
automatically. The other provisioners are staged but must be triggered
explicitly with `vagrant provision --provision-with <name>`. This is what
`cluster-deploy.sh` does for you.

### 3.5 LB node definition (haproxy1, haproxy2)

```ruby
LB_VMS.each do |name|
  ip   = eval("NODE_IP_#{name}")
  host = eval("NODE_HOST_#{name}")     # pghaproxy1 / pghaproxy2

  config.vm.define name.to_sym do |target_config|
    target_config.vm.host_name = host
    target_config.vm.provider "virtualbox" do |v|
      v.memory = 1024; v.cpus = 1
    end
    target_config.vm.network "private_network", ip: ip
    target_config.vm.provision :file, source: 'vagrant-configs/cluster.conf', destination: '/tmp/cluster.conf'
    target_config.vm.provision :shell, :path => 'vagrant-configs/common-setup.sh',  :args => host
    target_config.vm.provision :shell, :path => 'vagrant-configs/haproxy-setup.sh'   # always-on
    target_config.vm.provision :shell, :path => 'vagrant-configs/keepalived-setup.sh', :args => host, run: "never"
  end
end
```

`haproxy-setup.sh` runs on `vagrant up`. Keepalived is staged for later
because it needs haproxy1 to come up before haproxy2 (to elect a clean
MASTER/BACKUP pair).

---

## 4. common-setup.sh — what every node gets

Run on all 8 VMs.

| Step | Command                                                                 | Why |
| ---- | ----------------------------------------------------------------------- | --- |
| 1    | `dnf install -y epel-release` + a curated package list                   | epel for `jq`, `policycoreutils`, etc. |
| 2    | `systemctl disable --now firewalld`                                     | Private lab; rules would just get in the way. **Don't do this in production.** |
| 3    | `setenforce 0; sed ... SELINUX=permissive`                              | Avoids the very common "postgres can't write /var/lib/pgsql" SELinux trap during demos. |
| 4    | `systemctl enable --now chronyd`                                        | NTP — Patroni uses `ttl`/timestamps and a skewed clock breaks leader election. |
| 5    | `cat > /etc/hosts <<EOF ... ${HOSTS_ENTRIES}`                           | Every node resolves every other by short name. No DNS dependency. |
| 6    | `hostnamectl set-hostname ${NODE_NAME}`                                 | The Vagrant `vm.host_name` may not stick without this on EL9. |
| 7    | `sysctl --system` with `99-pg-ha.conf`                                  | Bigger socket backlog, TCP keepalives, kernel file limits — all things Patroni/PG benefit from. |

The `sysctl` settings in plain English:

| Key | Value | Meaning |
| --- | --- | --- |
| `vm.swappiness = 1` | avoid swapping; PG uses its own cache |
| `vm.dirty_*_ratio` | smaller dirty pages → smoother writes |
| `net.ipv4.tcp_keepalive_*` | shorter TCP keepalives → faster detection of dead peers |
| `net.core.somaxconn = 4096` | accept queue large enough for many simultaneous connections |
| `fs.file-max = 2097152` | enough FDs for postgres + patroni + etcd on one box |

---

## 5. etcd-setup.sh — the 3-member DCS

Runs on postnode1, postnode2, postnode3. **All three must share the same
`--initial-cluster` and `--initial-cluster-token`.**

```bash
ETCD_VER=3.5.21
# detect arch (aarch64 vs x86_64) and download matching tarball from GitHub
curl -fsSL -o etcd.tar.gz "https://github.com/etcd-io/etcd/releases/download/v${ETCD_VER}/etcd-v${ETCD_VER}-linux-${ETCD_ARCH}.tar.gz"
install -m 0755 etcd /usr/local/bin/etcd
install -m 0755 etcdctl /usr/local/bin/etcdctl
```

### 5.1 etcd config (`/etc/etcd/etcd.conf`)

| Variable | Example | Meaning |
| --- | --- | --- |
| `ETCD_NAME` | `postnode1` | Cluster member name |
| `ETCD_LISTEN_CLIENT_URLS` | `http://192.168.32.170:2379,http://127.0.0.1:2379` | Ports etcd accepts client (Patroni) traffic on |
| `ETCD_ADVERTISE_CLIENT_URLS` | `http://192.168.32.170:2379` | What it tells other members to use |
| `ETCD_LISTEN_PEER_URLS` | `http://192.168.32.170:2380` | Port for member↔member traffic |
| `ETCD_INITIAL_ADVERTISE_PEER_URLS` | `http://192.168.32.170:2380` | Same, for cluster formation |
| `ETCD_INITIAL_CLUSTER` | `postnode1=http://192.168.32.170:2380,postnode2=...,postnode3=...` | All 3 expected members |
| `ETCD_INITIAL_CLUSTER_TOKEN` | `pgvms-etcd-cluster-token` | Shared secret — two clusters can run on the same network safely |
| `ETCD_INITIAL_CLUSTER_STATE` | `new` | Bootstrap from scratch |
| `ETCD_DATA_DIR` | `/var/lib/etcd/default.etcd` | WAL + snapshots |

### 5.2 The crucial flag: `--enable-v2=true`

> python-etcd (which `patroni[etcd3]` pulls in) only speaks the **v2
> protocol**. Without this flag Patroni can read config from etcd v3 keys
> but cannot write the lock. You would see `KeyError` in the Patroni log
> and the cluster would never form a leader.

### 5.3 systemd unit highlights

```ini
Environment=ETCD_UNSUPPORTED_ARCH=aarch64   # silences the upstream warning
ExecStart=/usr/local/bin/etcd --name=${NODE} --data-dir=/var/lib/etcd/default.etcd \
  --listen-client-urls=http://${IP}:2379,http://127.0.0.1:2379 \
  --advertise-client-urls=http://${IP}:2379 \
  --listen-peer-urls=http://${IP}:2380 \
  --initial-advertise-peer-urls=http://${IP}:2380 \
  --initial-cluster=${INITIAL_CLUSTER} \
  --initial-cluster-token=${CLUSTER_TOKEN} \
  --initial-cluster-state=${INITIAL_CLUSTER_STATE} \
  --enable-v2=true
Restart=on-failure
RestartSec=5s
LimitNOFILE=65536
```

### 5.4 The "wipe if not healthy" trick

```bash
if /usr/local/bin/etcdctl ... endpoint health >/dev/null 2>&1; then
  echo "etcd already healthy — keeping existing data dir"
else
  rm -rf /var/lib/etcd/default.etcd
  mkdir -p /var/lib/etcd/default.etcd
  chmod 700 /var/lib/etcd/default.etcd
fi
```

This makes the script **idempotent**: if you re-run it on a broken node,
it wipes and re-joins. If etcd is already fine, it leaves the data alone.

---

## 6. pg-setup.sh — PostgreSQL 16 + Patroni

Runs on every postnode. Two phases:

1. Install PostgreSQL 16 from PGDG and Patroni from pip.
2. Write `/etc/patroni/patroni.yml`, the systemd unit, and a
   `post_bootstrap` script.

### 6.1 The PGDG install (aarch64 vs x86_64)

```bash
case "$ARCH" in
  aarch64|arm64)
    PGDG_REPO="https://download.postgresql.org/pub/repos/yum/reporpms/EL-9-aarch64/pgdg-redhat-repo-latest.noarch.rpm"
    PGDG_KEY_URL="https://yum.postgresql.org/keys/PGDG-RPM-GPG-KEY-AARCH64-RHEL"
    PGDG_KEY_FILE="/etc/pki/rpm-gpg/PGDG-RPM-GPG-KEY-AARCH64-RHEL"
    ;;
  x86_64|amd64)
    PGDG_REPO="https://download.postgresql.org/pub/repos/yum/reporpms/EL-9-x86_64/pgdg-redhat-repo-latest.noarch.rpm"
    PGDG_KEY_URL="https://yum.postgresql.org/keys/PGDG-RPM-GPG-KEY-RHEL"
    PGDG_KEY_FILE="/etc/pki/rpm-gpg/PGDG-RPM-GPG-KEY-RHEL"
esac
```

> The aarch64 architecture is a real gotcha. The standard EL-9 PGDG repo
> RPM does **not** work on aarch64 (Apple Silicon, Graviton, etc.), and the
> default key import fails. This script handles both architectures.

Then:
```bash
dnf -qy module disable postgresql          # disable AppStream's PG
dnf install -y postgresql16-server postgresql16-contrib
pip3 install --upgrade pip
pip3 install "patroni[etcd3]" psycopg2-binary   # [etcd3] = etcd v2 + v3 client
```

### 6.2 `/etc/patroni/patroni.yml` — every key explained

```yaml
scope: pg-cluster                   # all 6 nodes share this DCS scope
namespace: /service/                # keys live under /service/pg-cluster/
name: postnode1                     # THIS node's name (set per-VM by the script)
```

**REST API** — used by HAProxy's `httpchk` to know if a node is primary/replica:
```yaml
restapi:
  listen: 0.0.0.0:8008              # bind on all interfaces
  connect_address: 192.168.32.170:8008
```

**etcd endpoints** — Patroni reads/writes leader keys here:
```yaml
etcd:
  hosts:
    - 192.168.32.170:2379
    - 192.168.32.171:2379
    - 192.168.32.172:2379
```

**bootstrap / DCS** — the **first** node uses this; the rest ignore it:
```yaml
bootstrap:
  dcs:
    ttl: 30                         # leader key expires after 30s if not renewed
    loop_wait: 10                   # how often each node checks for changes
    retry_timeout: 10               # how long a node tries an action before giving up
    maximum_lag_on_failover: 1048576 # bytes; don't failover to a replica >1MB behind
    postgresql:
      use_pg_rewind: true           # enable `pg_rewind` for fast rejoin after divergence
      use_slots: true               # use replication slots (prevents WAL loss)
      parameters:
        wal_level: replica          # required for streaming replication
        hot_standby: "on"           # allows reads on replicas
        max_wal_senders: 10         # max concurrent replication connections
        max_replication_slots: 10   # max named replication slots
        wal_log_hints: "on"         # required by pg_rewind
        logging_collector: "on"     # write logs to file (good for debugging demos)
  initdb:
    - encoding: UTF8
    - data-checksums                # detect silent data corruption (rejoin safety)
```

**postgresql** — runtime settings:
```yaml
postgresql:
  listen: 0.0.0.0:5432
  connect_address: 192.168.32.170:5432
  data_dir: /var/lib/pgsql/16/data
  bin_dir:  /usr/pgsql-16/bin        # so Patroni can find pg_ctl, initdb, etc.
  pgpass:  /tmp/pgpass0              # Patroni writes pgpass here for its own calls
  authentication:
    superuser:
      username: postgres
      password: "Postgres@123"
    replication:
      username: replicator
      password: "Replicator@123"
    rewind:                          # credentials for `pg_rewind` calls
      username: postgres
      password: "Postgres@123"
  parameters:
    unix_socket_directories: '/tmp'  # where Patroni looks for the local socket
  pg_hba:
    - local   all   all                  trust       # local socket = no password
    - host    all   all   127.0.0.1/32   md5
    - host    all   all   192.168.32.0/16 md5
    - host    replication replicator 127.0.0.1/32 md5
    - host    replication replicator 192.168.32.0/16 md5
  post_bootstrap:
    script: /usr/local/bin/patroni-post-bootstrap.sh
    threshold: 30                    # run once, within 30s of first bootstrap
```

**tags** — control failover / load-balancing behavior:
```yaml
tags:
  nofailover: false        # this node is eligible to become leader
  noloadbalance: false     # HAProxy can route reads here
  clonefrom: false         # don't allow `patronictl clone` from this node
  nosync: false            # this node uses synchronous replication if enabled
```

### 6.3 `patroni-post-bootstrap.sh`

```bash
PSQL="/usr/pgsql-16/bin/psql -U postgres -d postgres -tAc"
$PSQL -c "ALTER USER postgres WITH PASSWORD 'Postgres@123';"
$PSQL -c "SELECT 1 FROM pg_roles WHERE rolname='admin'" | grep -q 1 || \
  $PSQL -c "CREATE USER admin WITH SUPERUSER PASSWORD 'Admin@123';"
```

> Uses the **local socket** (`local all all trust` in `pg_hba.conf`), so
> it can run **before** the postgres password has been set. This avoids
> the chicken-and-egg where the bootstrap step needs a password it hasn't
> been told yet.

### 6.4 The systemd unit

```ini
[Service]
User=postgres                                  # Patroni must run as postgres
Group=postgres
Environment=PATRONI_ETCD3_HOSTS=192.168.32.170:2379,192.168.32.171:2379,192.168.32.172:2379
Environment=ETCDCTL_API=3
ExecStart=/usr/local/bin/patroni /etc/patroni/patroni.yml
Restart=on-failure
RestartSec=10s
LimitNOFILE=65536
```

`After=network.target etcd.service` and `Wants=etcd.service` ensure
Patroni starts after etcd is up on the same box.

### 6.5 The data-dir wipe

```bash
rm -rf /var/lib/pgsql/16/data
mkdir -p /var/lib/pgsql/16/data
chown -R postgres:postgres /var/lib/pgsql/16/data
chmod 700 /var/lib/pgsql/16/data
systemctl disable --now postgresql-16   # disable the OS PG service
systemctl enable --now patroni          # start Patroni
```

> If a previous Patroni run left data with a different `system_id`, the
> new Patroni refuses to join ("system ID mismatch"). Wiping the data
> dir before starting makes the script idempotent. **And we disable the
> OS postgresql-16 service** so it can't race Patroni for the data dir.

---

## 7. haproxy-setup.sh — TCP load balancer

Runs on haproxy1 and haproxy2. The full config:

```haproxy
global
    log         127.0.0.1 local2
    chroot      /var/lib/haproxy
    pidfile     /var/run/haproxy.pid
    maxconn     4000
    user        haproxy
    group       haproxy
    daemon
    stats socket /var/lib/haproxy/stats    # socat can query live state

defaults
    mode                    tcp            # L4 proxy, not L7 (PG speaks its own protocol)
    log                     global
    option                  tcplog         # log TCP connection info
    option                  dontlognull    # skip "empty" health checks
    retries                 3
    timeout connect         10s
    timeout client          1m
    timeout server          1m

frontend pg_write_front
    bind *:5000                            # VIP_PORT_WRITE
    default_backend pg_write_back

frontend pg_read_front
    bind *:5001                            # VIP_PORT_READ
    default_backend pg_read_back

backend pg_write_back
    option httpchk GET /primary             # Patroni REST endpoint
    http-check expect status 200            # 200 OK == I'm the primary
    default-server inter 3s fall 3 rise 2 on-marked-down shutdown-sessions
    server postnode1 192.168.32.170:5432 maxconn 300 check port 8008
    server postnode2 192.168.32.171:5432 maxconn 300 check port 8008
    ... (postnode3..6)

backend pg_read_back
    balance roundrobin                      # spread reads
    option httpchk GET /replica             # Patroni endpoint
    http-check expect status 200
    default-server inter 3s fall 3 rise 2 on-marked-down shutdown-sessions
    server postnode1 192.168.32.170:5432 maxconn 300 check port 8008
    ... (postnode2..6)

listen stats
    bind *:8080
    mode http
    stats enable
    stats uri /stats
    stats refresh 10s
    stats realm HAProxy Statistics
    stats auth admin:admin@123              # HAPROXY_STATS_USER/PASSWORD
```

### What the two backends mean

- **`pg_write_back`** — only the current primary returns `200` on
  `GET /primary`. As soon as Patroni does a failover, the new primary
  starts returning 200 and the old one starts returning `404` (or its
  `role` no longer matches). HAProxy marks the old server `DOWN` and
  the new one `UP`. **No application change needed.**

- **`pg_read_back`** — every replica returns `200` on `GET /replica`.
  HAProxy round-robins over the 5 replicas (since one of the 6 is the
  primary). The primary itself also answers, so it's a "6-way round
  robin with the primary eligible". If you want to exclude the primary
  from read traffic, set the primary's `noloadbalance` tag in
  `patroni.yml`.

### `default-server inter 3s fall 3 rise 2 on-marked-down shutdown-sessions`

- `inter 3s` — health check every 3s
- `fall 3` — mark DOWN after 3 failed checks
- `rise 2` — mark UP after 2 successful checks
- `on-marked-down shutdown-sessions` — kill existing TCP connections
  the moment a server is marked DOWN (no 1-minute `timeout client` wait)

### The `maxconn 300 check port 8008`

- `maxconn 300` per backend server
- `check port 8008` — the health check happens against Patroni's REST
  API (which already does the /primary or /replica check internally),
  not the PG port itself

---

## 8. keepalived-setup.sh — the floating VIP

Runs on haproxy1 (MASTER) and haproxy2 (BACKUP). haproxy1 must come up
**first** so that its priority (110) wins the VRRP election.

### 8.1 The health-check script

```bash
# /etc/keepalived/check_haproxy.sh
if pgrep -x haproxy > /dev/null; then
    exit 0                       # HAProxy is running -> keep the VIP
else
    systemctl start haproxy
    sleep 2
    pgrep -x haproxy > /dev/null && exit 0 || exit 1
fi
```

> If HAProxy dies, the script tries to restart it. If it still won't come
> up, Keepalived subtracts 20 from this node's priority, which makes
> haproxy2's priority (100) higher than this node's (110-20=90). VIP
> moves to the other side.

### 8.2 The Keepalived config

```nginx
vrrp_script check_haproxy {
    script "/etc/keepalived/check_haproxy.sh"
    interval 2                   # run every 2s
    weight  -20                  # on failure, subtract 20 from priority
    fall     3                   # 3 failures -> script considered failed
    rise     2                   # 2 successes -> script considered ok again
}

vrrp_instance PG_VIP {
    state MASTER                  # overridden to BACKUP on haproxy2
    interface enp0s8              # auto-detected in the script
    virtual_router_id 51          # KEEPALIVED_ROUTER_ID — must match on both peers
    priority 110                  # 100 on haproxy2
    advert_int 1                  # VRRP advert every 1s
    authentication {
        auth_type PASS
        auth_pass pgcluster       # KEEPALIVED_AUTH — shared secret
    }
    unicast_src_ip 192.168.50.160  # this node's LB-subnet IP
    unicast_peer {
        192.168.50.131             # the other node's LB-subnet IP
    }
    virtual_ipaddress {
        192.168.50.150/24          # VIP_WRITE
    }
    track_script {
        check_haproxy             # run the health check, fail VIP if it fails
    }
    notify_master "/bin/echo 'haproxy1 is MASTER' | logger -t keepalived"
    notify_backup "/bin/echo 'haproxy1 is BACKUP' | logger -t keepalived"
    notify_fault   "/bin/echo 'haproxy1 FAULT'       | logger -t keepalived"
}
```

### Why unicast instead of multicast

Some cloud / VM networks block multicast. Using `unicast_src_ip` +
`unicast_peer` makes VRRP work on plain unicast networks too.

### Why haproxy1 always wins the election initially

- Priority 110 > priority 100
- First to send an advert at startup claims MASTER
- If haproxy1 dies, the BACKUP timer expires after
  `3 × advert_int = 3s` and haproxy2 takes over.

---

## 9. How a failover actually works

Walk through this live in your demo:

1. **Client** opens a TCP connection to `192.168.50.150:5000`.
2. **Switch** routes that to the node currently holding the VIP — say haproxy1.
3. **HAProxy (haproxy1)** accepts, looks at its `pg_write_back` health
   check, sees that `postnode3` is returning 200 on `GET /primary`.
4. **HAProxy** opens a connection to `192.168.32.172:5432` and pipes
   bytes between client and postnode3.
5. **Patroni on postnode3** holds the leader key in etcd at
   `/service/pg-cluster/leader`. It renews the key every `ttl/3 = 10s`.

**Now we kill postnode3:** `sudo systemctl stop patroni`.

6. Patroni on postnode3 stops renewing the leader key.
7. After `ttl = 30s` the key expires in etcd.
8. The other Patroni nodes see the expiry on their next `loop_wait = 10s`
   and start a leader election (etcd's `election` is essentially
   `CREATE /service/pg-cluster/leader` with a TTL — first to write wins).
9. Suppose postnode5 wins. It calls `pg_ctl promote` and starts
   answering `200` on `GET /primary`.
10. HAProxy's health check on postnode5 transitions from `fail` to
    `up` (2 successful checks × 3s = ~6s).
11. HAProxy's health check on postnode3 transitions from `up` to
    `down` (3 failed checks × 3s = ~9s) and `on-marked-down
    shutdown-sessions` kills any open TCP connections to postnode3.
12. New client connections to `192.168.50.150:5000` now land on
    postnode5 instead. The **client never sees an IP change** because
    the VIP stays put.
13. When postnode3 comes back (`systemctl start patroni`), Patroni
    runs `pg_rewind` (because `use_pg_rewind: true` and
    `wal_log_hints: "on"`) and rejoins as a replica.

**Total client-visible downtime:** ~30s TTL + ~9s HAProxy fall = ~40s.
This is what `pglab test` automates.

---

## 10. The CLI: `pglab` (single entry point)

| Command | What it does |
| --- | --- |
| `pglab up` | `vagrant up` — boot all 8 VMs |
| `pglab down` | `vagrant halt` — stop VMs, keep state |
| `pglab deploy` | full provisioning (post-teardown) |
| `pglab teardown` | destroy VMs + host-only networks |
| `pglab reset` | teardown + deploy in one shot (~25 min) |
| `pglab status` | VM state + etcd + Patroni + HAProxy + VIP |
| `pglab test` / `pglab failover` | stop current leader, verify failover |
| `pglab console` / `pglab psql` | open psql via the VIP |
| `pglab ssh <node>` | ssh into a specific VM |
| `pglab logs <node> [svc]` | tail journalctl (default: `patroni`) |

`pglab_nodes.sh` is the lower-level per-node control:

| Command | What it does |
| --- | --- |
| `start_cluster` | boot VMs + start patroni on every node + force election |
| `stop_cluster` | stop patroni + halt VMs |
| `start_leader [postnodeN]` | start a node and force it to be leader |
| `stop_leader` | stop the current leader (auto-failover) |
| `start_replica postnodeN` | start a single replica |
| `stop_replica postnodeN` | stop a single replica |
| `restart_all` | restart patroni on every node + force leader |
| `wipe_cluster` | teardown + redeploy (~25 min) |

---

## 11. Demo script (suggested)

1. **`./pglab status`** — show the green cluster.
2. **`./pglab console`** — `SELECT pg_is_in_recovery(), inet_server_addr();` on the VIP.
3. **`./pglab test`** — auto-failover demo. Watch:
   - `patronictl list` shows a new leader ~30s in
   - the new leader's IP appears in the read output
4. **`vagrant ssh postnode3`** then `systemctl start patroni` — show the old leader rejoins as a replica.
5. **`vagrant ssh haproxy1`** then `ip addr show` — show the VIP is on haproxy1.
6. **`vagrant ssh haproxy1`** then `sudo systemctl stop haproxy` — show the VIP move to haproxy2 within ~6s.
7. **`curl http://192.168.50.160:8080/stats`** — show the HAProxy dashboard (admin / admin@123).
8. **`/pglab teardown` / `pglab deploy`** (optional) — show how idempotent the install is.

---

## 12. Troubleshooting quick-reference

| Symptom | Where to look | Likely cause |
| --- | --- | --- |
| `patronictl list` shows no leader for >90s | `journalctl -u patroni` on every postnode | etcd quorum lost; check `etcdctl endpoint health` |
| `system ID mismatch` on a node | `journalctl -u patroni` | The data dir was not wiped; `rm -rf /var/lib/pgsql/16/data && systemctl start patroni` |
| HAProxy always routes to a single node | `/var/log/haproxy.log`; `httpchk` results on `:8080/stats` | One of the backends is flapping; check Patroni REST on `:8008` |
| VIP not present on either LB | `journalctl -u keepalived` on both LBs | `auth_pass` mismatch, or `virtual_router_id` mismatch |
| `etcdctl` reports "no help topic for v2" | `patronictl list` complains about v2 API | You forgot `--enable-v2=true` in the etcd unit |
| `psql` connection refused via VIP | `nc -z 192.168.50.150 5000` from the host | VIP not yet bound — wait or restart keepalived |

---

## 13. Demo scenarios cookbook — 8 scripted HA stories

> Each scenario is a **self-contained story**: the *setup* (what is the
> initial cluster state), the *action* (what you do on stage), the
> *expected observation* (what the audience sees in 5–60 seconds), and the
> *interpretation* (why this proves HA). Use them in any order during the
> public-forum demo.

---

### Scenario 1 — "Scheduled maintenance" (graceful leader switch)

> **Story:** "A DBA needs to upgrade the OS on the current primary. With
> Patroni this is a one-line command — clients see at most a few hundred
> milliseconds of reconnect."

**Setup**
- Current leader: `postnode3`. Confirm with `patronictl list`.
- All 6 DB nodes running; HAProxy healthchecks green; VIP on `haproxy1`.

**Action**
```bash
vagrant ssh postnode3 -c "sudo /usr/local/bin/patronictl -c /etc/patroni.yml failover --candidate postnode5 --force"
```

**Expected observation** (~3–8 seconds total)
1. `postnode3` status flips from `Leader` to `replica` in `patronictl list`.
2. `postnode5` status flips from `replica` to `Leader`.
3. Existing psql sessions briefly reconnect; no data loss.

**Interpretation**
> The DCS lock is moved with `pg_ctl promote` on the candidate. Because we
> picked the target explicitly, there is no race — no quorum wait, no
> `ttl` countdown. This is the safest failover path. **Real-world rule:**
> if a human is in the loop, *always* use `patronictl failover`, never
> just `systemctl stop patroni`.

---

### Scenario 2 — "Leader crashes hard" (unplanned failover)

> **Story:** "It's 2 AM. The primary's kernel panics. How long until
> clients are back?"

**Setup**
- Leader is `postnode5`. Streaming replication healthy on `postnode1, 2, 3, 4, 6`.

**Action**
```bash
vagrant ssh postnode5 -c "sudo systemctl kill -s SIGKILL patroni"   # hard kill
# or simulate kernel panic:
vagrant ssh postnode5 -c "echo c | sudo tee /proc/sysrq-trigger"
```

**Expected observation** (timed)
| t (s) | Event |
| ----- | ----- |
| 0     | Leader goes silent. Existing client sessions are still open but will start failing on commit. |
| ~30   | `ttl=30` expires. The DCS key `/service/pg-cluster/leader` is freed. |
| ~32   | One of the other nodes (say `postnode1`) wins the etcd lock. Patroni runs `pg_ctl promote`. |
| ~35   | `postnode1` starts answering `200` on `/primary`. HAProxy's `option httpchk GET /primary` flips it to UP after `rise 2` (×3s = 6s). |
| ~41   | HAProxy's `fall 3` (×3s = 9s) marks `postnode5` DOWN and `on-marked-down shutdown-sessions` kills any lingering TCP sessions. |
| ~42   | New client connections land on `postnode1`. **Downtime window: ~42 seconds.** |

**Interpretation**
> This number is the headline SLA. For a public forum the slide is
> *"Total client-visible downtime: <45 seconds including network
> detection."* Every part of the chain (etcd TTL, Patroni loop_wait,
> HAProxy fall/rise) is tunable to trade failover speed vs risk of
> false-positive failovers.

---

### Scenario 3 — "Replica crashes" (no client impact)

> **Story:** "A replica fails. Do clients notice?"

**Setup**
- Leader: `postnode5`. Replicas: 1, 2, 3, 4, 6.

**Action**
```bash
vagrant ssh postnode4 -c "sudo systemctl stop patroni"
```

**Expected observation**
1. Patroni logs on the other nodes: `Lock owner: postnode5; I am postnode2`.
2. `patronictl list` shows `postnode4` as `replica` with state `stopped`.
3. **Write traffic is unaffected** — postnode5 is still leader.
4. **Read traffic may be slower** — round-robin has one fewer replica.

**Interpretation**
> Replica loss is a no-event for clients. Patroni handles it gracefully —
> no quorum is involved because the DCS lock is still on postnode5. This
> is what makes the architecture "N+1 friendly": you can lose replicas
> without losing writes.

---

### Scenario 4 — "etcd loses a member" (still quorum)

> **Story:** "One etcd node dies. Patroni keeps working because quorum is intact."

**Setup**
- etcd members: `postnode1, postnode2, postnode3`. Leader: postnode5 (PG leader, separate Raft).

**Action**
```bash
vagrant ssh postnode3 -c "sudo systemctl stop etcd"
```

**Expected observation**
```bash
vagrant ssh postnode1 -c "etcdctl endpoint status --cluster -w table"
# ↓ only 2 endpoints healthy, but cluster is still "healthy"
```
| ENDPOINT | ID | IS LEADER |
| --- | --- | --- |
| https://192.168.32.170:2379 | ... | true |
| https://192.168.32.171:2379 | ... | false |
| https://192.168.60.172:2379 | … | … **unhealthy** |

- `patronictl list` is unchanged. PG leader is still `postnode5`.

**Interpretation**
> 2-of-3 etcd is a quorum. Patroni keeps functioning. The DCS is the
> *one* piece that, if lost in majority, breaks everything (see
> Scenario 5). That's why we run it on 3 nodes — **not 2**.

---

### Scenario 5 — "etcd loses quorum" (cluster frozen, *no* failover)

> **Story:** "Two etcd nodes die simultaneously. What happens?"
> *Important: this is the **one** failure mode where the cluster looks broken but isn't — the primary keeps serving writes.*

**Setup**
- etcd members: 1, 2, 3. Two of them crash.

**Action**
```bash
vagrant ssh postnode1 -c "sudo systemctl stop etcd"
vagrant ssh postnode2 -c "sudo systemctl stop etcd"
```

**Expected observation**
1. `etcdctl endpoint status` returns "no endpoints reachable" (only postnode3 left, can't form quorum).
2. `patronictl list` shows the **same** leader — Patroni can't renew the lock but also can't fail over (no quorum to elect a new one).
3. **The PG primary keeps serving reads and writes.** Open psql from another terminal — it works.
4. After 30s (`ttl`), the etcd key technically expires, but no one is allowed to take it without quorum.

**Interpretation**
> **This is intentional.** A common HA anti-pattern is "panic promote on
> any failure." If we did that, we'd risk split-brain: two PG primaries
> writing simultaneously. By freezing during etcd quorum loss, Patroni
> trades a small amount of unavailability for **strong consistency**.
> When even one of postnode1/2 comes back, etcd re-forms quorum and
> Patroni resumes its normal heartbeat loop.

> **The public-forum takeaway:** *"During an etcd outage, your data is
> still safe. You just can't change who the leader is until etcd
> recovers."*

---

### Scenario 6 — "HAProxy dies" (VIP moves, no client downtime)

> **Story:** "A load-balancer VM dies. The other one takes over automatically."

**Setup**
- VIP `192.168.50.150` is currently on `haproxy1`. `ip addr show` confirms.

**Action**
```bash
vagrant ssh haproxy1 -c "sudo systemctl stop haproxy"
```

**Expected observation** (timed)
| t (s) | Event |
| ----- | ----- |
| 0     | haproxy1's HAProxy process is killed. |
| ~6    | Keepalived's `check_haproxy` script reports failure (fall 3 × interval 2 = 6s). haproxy1's priority drops from 110 → 90 (weight -20). |
| ~7    | haproxy1 stops sending VRRP adverts. haproxy2 takes over and binds `192.168.50.150` to its interface. |
| ~10   | From outside: `ping 192.168.50.150` keeps replying — just now it's coming from haproxy2's MAC. |

**Interpretation**
> `arping` happens automatically (Keepalived sends a gratuitous ARP) so
> the upstream switch immediately re-learns the VIP's new location.
> Existing TCP connections through the VIP **do not survive** — TCP is
> stateful and the original haproxy process is gone. New connections
> succeed within ~10s.

---

### Scenario 7 — "Both HAProxies die" (full LB outage, PG still serving)

> **Story:** "Both load balancers die. Is the database still healthy?"

**Setup**
- All 6 PG nodes running. Both haproxy VMs running.

**Action**
```bash
vagrant ssh haproxy1 -c "sudo systemctl stop haproxy keepalived"
vagrant ssh haproxy2 -c "sudo systemctl stop haproxy keepalived"
```

**Expected observation**
- `ping 192.168.50.150` **fails** (no node owns the VIP).
- From your laptop: `psql -h 192.168.32.170 -p 5432 ...` **still works** — the PG tier is untouched.
- `patronictl list` still shows a leader.

**Interpretation**
> This is the **blast-radius demo**: when the LB tier dies, the DB tier
> is unaffected. Recovery is just `systemctl start haproxy keepalived` on
> either VM. The VIP comes back on whichever one wins the election.
>
> **Public-forum takeaway:** *"The architecture fails in layers. A load
> balancer outage doesn't mean a database outage."*

---

### Scenario 8 — "Read/write split demonstration" (the killer demo)

> **Story:** "Show the audience that writes go to one node and reads go to many — automatically, without app code changes."

**Setup**
- Open 3 terminals. All connect to the VIP. Watch where the traffic lands.

**Terminal A** — write workload via VIP port 5000 (writes)
```bash
for i in {1..5}; do
  PGPASSWORD='Admin@123' psql -h 192.168.50.150 -p 5000 -U admin -d postgres \
    -c "INSERT INTO scenario_demo(ts, who) VALUES (now(), 'write')" \
    -c "SELECT pg_backend_pid(), inet_server_addr();" 2>&1 | tail -2
  sleep 1
done
```
**Expected:** every row shows the **same** `inet_server_addr` (the leader's IP, e.g. `192.168.32.172`).

**Terminal B** — read workload via VIP port 5001 (reads)
```bash
for i in {1..10}; do
  PGPASSWORD='Admin@123' psql -h 192.168.50.150 -p 5001 -U admin -d postgres \
    -c "SELECT pg_is_in_recovery(), inet_server_addr();" 2>&1 | tail -2
  sleep 1
done
```
**Expected:** `pg_is_in_recovery()` is `t` for **every** read, and `inet_server_addr()` rotates across the 5 replicas.

**Terminal C** — induce a failover mid-demo
```bash
vagrant ssh postnode5 -c "sudo systemctl stop patroni"   # if postnode5 was leader
```
**Expected:** Terminal A's writes may briefly fail (~30s) then succeed on the new leader. Terminal B's reads keep flowing throughout — possibly slow while replicas resync, but never interrupted.

**Interpretation**
> *"This is the actual business value: developers never write
> `if is_write then connect_to(leader) else connect_to(random_replica)`.
> Patroni + HAProxy handle it. Apps just connect to the VIP."*

---

## 14. Connection cheatsheet

```bash
# Write (via VIP, always to the current leader):
PGPASSWORD='Admin@123' psql -h 192.168.50.150 -p 5000 -U admin -d postgres

# Read (via VIP, round-robin over replicas):
PGPASSWORD='Admin@123' psql -h 192.168.50.150 -p 5001 -U admin -d postgres

# Direct to a specific node (bypass HAProxy, useful for debugging):
PGPASSWORD='Admin@123' psql -h 192.168.32.170 -p 5432 -U admin -d postgres

# Patroni REST (status, leader key, etc.):
curl http://192.168.32.170:8008/primary
curl http://192.168.32.170:8008/replica
curl http://192.168.32.170:8008/cluster

# HAProxy stats dashboard:
http://192.168.50.160:8080/stats   # admin / admin@123

# Cluster state from any postnode:
sudo /usr/local/bin/patronictl -c /etc/patroni/patroni.yml list

# Force a manual failover (graceful):
sudo /usr/local/bin/patronictl -c /etc/patroni/patroni.yml failover
```
