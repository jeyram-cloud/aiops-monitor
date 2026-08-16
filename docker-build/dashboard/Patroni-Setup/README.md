# Patroni Setup Bundle

Self-contained snapshot of the pglab Patroni HA cluster scripts. Everything
in this directory is **location-independent**: every script anchors itself
on `$(dirname "$0")`, so the same files run identically from any path on
disk.

## Contents

```
Patroni-Setup/
├── Vagrantfile                          # 6 DB + 2 LB VMs; reads cluster.conf for IPs
├── pglab                                # top-level lifecycle/inspection entrypoint
├── pglab_nodes.sh                       # fine-grained patroni/node control
├── vagrant-configs/
│   ├── cluster.conf                     # SINGLE source of truth: IPs, hostnames,
│   │                                    #           VIPs, credentials, etcd members
│   ├── cluster-deploy.sh                # full provisioning driver
│   ├── common-setup.sh                  # per-node dependencies (all 8 VMs)
│   ├── etcd-setup.sh                    # etcd cluster (postnode1..3)
│   ├── pg-setup.sh                      # PostgreSQL 16 + Patroni on postnode1..6
│   ├── haproxy-setup.sh                 # HAProxy on haproxy1..2 (ports 5000/5001)
│   ├── keepalived-setup.sh              # VIP failover (192.168.50.150)
│   ├── run-all.sh                       # runs every *.sh in this dir in fixed order
│   └── teardown.sh                      # destroy VMs + clean host-only networks
└── README.md                            # this file
```

## Quick start (from this directory)

```bash
# boot the cluster (idempotent — safe to re-run)
bash pglab up

# full provisioning (~25 min first time)
bash pglab deploy

# verify everything is healthy
bash pglab status

# destroy + redeploy from scratch (one shot)
bash pglab reset
```

## Provision a brand-new cluster from the dashboard

The Patroni Setup hub (`/patroni-setup.html`) has a "Provision new
cluster" card. Provide an absolute target directory and the dashboard
will:

1. Create that directory
2. Copy `Vagrantfile`, `pglab`, `pglab_nodes.sh`, and the entire
   `vagrant-configs/` tree into it
3. Return the new directory listing + next-step commands

The copied bundle is fully self-contained — edit `vagrant-configs/cluster.conf`
in the new directory to change IPs, hostnames, or credentials before
running `vagrant up`.

## Subcommand reference

### LIFECYCLE (run in this order for a fresh build)

| command          | what it does                                                  |
| ---------------- | ------------------------------------------------------------- |
| `pglab up`       | boot all VMs (vagrant up)                                     |
| `pglab down`     | halt all VMs (state preserved)                                |
| `pglab deploy`   | full provisioning (vagrant up + per-VM setup, ~25 min)        |
| `pglab teardown` | destroy VMs + clean host-only networks                        |
| `pglab reset`    | teardown + deploy from scratch (one-shot recovery)            |

### INSPECTION

| command                 | what it does                                                |
| ----------------------- | ----------------------------------------------------------- |
| `pglab status`          | VM state + etcd + Patroni + HAProxy + VIP                   |
| `pglab test`            | HA failover test (stop leader, verify replica takes over)   |
| `pglab console`         | open psql via the VIP                                       |
| `pglab ssh <node>`      | ssh into a node                                             |
| `pglab logs <node> [s]` | tail journalctl for a service (default: patroni)            |

### FINE GRAINED (`./pglab_nodes.sh`)

| command                          | what it does                                                |
| -------------------------------- | ----------------------------------------------------------- |
| `start_cluster`                  | boot VMs + start patroni on every DB node + force election  |
| `stop_cluster`                   | stop patroni on every node + halt VMs                       |
| `start_leader [node]`            | boot VMs + force this node as leader                        |
| `stop_leader`                    | stop patroni on the current leader (auto-failover)          |
| `start_replica <node>`           | start patroni on a single node (joins as replica)           |
| `stop_replica <node>`            | stop patroni on a single node                               |
| `restart_all`                    | restart patroni on every DB node + force first as leader    |
| `wipe_cluster`                   | teardown + redeploy (DESTRUCTIVE, ~25 min)                  |

## Customizing

Edit `vagrant-configs/cluster.conf` to change IPs, hostnames, VIPs,
ports, or credentials. All scripts source this file at startup, so any
change requires:

```bash
bash pglab reset      # or teardown + deploy
```

The Vagrantfile bakes IPs into `/etc/hosts` on each VM, so the only safe
way to change the network layout is a full rebuild.

## Connect endpoints

After a successful deploy, the cluster is reachable via:

| service          | endpoint                                  |
| ---------------- | ----------------------------------------- |
| Patroni REST     | `http://<db_node>:8008/cluster`           |
| PostgreSQL write | `<vip_write>:<vip_port_write>`            |
| PostgreSQL read  | `<vip_read>:<vip_port_read>`              |
| HAProxy stats    | `http://<lb_node>:8080`                   |
| etcd             | `http://<etcd_node>:2379`                 |
