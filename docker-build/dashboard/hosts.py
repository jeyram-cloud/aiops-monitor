"""Inventory of monitored Vagrant VMs."""
import os
import subprocess
from typing import List, Optional

from dashboard.ssh_client import PRIVATE_KEY, DEFAULT_USER


VAGRANT_KEY_DIR = "/Users/jey/.vagrant/machines"
PGLAB_VAGRANT_DIR = "/Users/jey/pgvms/.vagrant/machines"


def _pgvms_key(vm: str) -> Optional[str]:
    """Return the per-VM private key path from the pgvms vagrant env
    (where the live cluster is actually defined).  Falls back to the
    global default if absent."""
    p = os.path.join(PGLAB_VAGRANT_DIR, vm, "virtualbox", "private_key")
    if os.path.isfile(p):
        return p
    return None


def _vagrant_key(vm: str) -> str:
    """Return the Vagrant private_key path for a given VM.  Preference:
    1) pgvms/.vagrant/machines (where the live cluster is)
    2) ~/.vagrant/machines
    3) global default id_rsa
    """
    pgvms_p = _pgvms_key(vm)
    if pgvms_p:
        return pgvms_p
    p = os.path.join(VAGRANT_KEY_DIR, vm, "virtualbox", "private_key")
    if os.path.isfile(p):
        return p
    return PRIVATE_KEY


def _vagrant_ssh_port(vm: str) -> int:
    """Return the host-side forwarded SSH port for a VM (e.g. 2222 for
    postnode1).  Read from `vagrant ssh-config <vm>`; falls back to 22.
    """
    pglab = "/Users/jey/pgvms/Vagrantfile"
    if os.path.isfile(pglab):
        try:
            out = subprocess.run(
                ["vagrant", "ssh-config", vm],
                cwd="/Users/jey/pgvms",
                capture_output=True, text=True, timeout=5,
            ).stdout
            for line in out.splitlines():
                if line.strip().startswith("Port "):
                    return int(line.split()[1])
        except Exception:
            pass
    return 22


PG_NODES = [
    {"name": "postnode1", "alias": "node1", "host": "192.168.32.170", "port": 22, "user": "vagrant", "key": _vagrant_key("postnode1")},
    {"name": "postnode2", "alias": "node2", "host": "192.168.32.171", "port": 22, "user": "vagrant", "key": _vagrant_key("postnode2")},
    {"name": "postnode3", "alias": "node3", "host": "192.168.32.172", "port": 22, "user": "vagrant", "key": _vagrant_key("postnode3")},
    {"name": "postnode4", "alias": "node4", "host": "192.168.32.173", "port": 22, "user": "vagrant", "key": _vagrant_key("postnode4")},
    {"name": "postnode5", "alias": "node5", "host": "192.168.32.174", "port": 22, "user": "vagrant", "key": _vagrant_key("postnode5")},
    {"name": "postnode6", "alias": "node6", "host": "192.168.32.175", "port": 22, "user": "vagrant", "key": _vagrant_key("postnode6")},
]

# Two haproxy nodes that sit in front of the Patroni cluster, plus the
# floating VIP that clients should connect to.
HAPROXY_NODES = [
    {"name": "haproxy1", "alias": "lb1", "host": "192.168.50.160",
     "key": _vagrant_key("haproxy1")},
    {"name": "haproxy2", "alias": "lb2", "host": "192.168.50.131",
     "key": _vagrant_key("haproxy2")},
]

# VIP that the keepalived pair floats between haproxy1 and haproxy2.
HAPROXY_VIP = "192.168.50.150"


def with_defaults(node: dict) -> dict:
    return {
        "user": DEFAULT_USER,
        "port": 22,
        "key":  _vagrant_key(node.get("name", "")),
        **node,
    }


def list_hosts() -> List[dict]:
    return [with_defaults(n) for n in PG_NODES]


def find_host(token: str) -> Optional[dict]:
    token = (token or "").strip().lower()
    for n in PG_NODES:
        if token in (n["name"].lower(), n["alias"].lower(), n["host"].lower()):
            return with_defaults(n)
    for n in HAPROXY_NODES:
        if token in (n["name"].lower(), n["alias"].lower(), n["host"].lower()):
            return with_defaults(n)
    return None


def list_haproxy() -> List[dict]:
    return [with_defaults(n) for n in HAPROXY_NODES]
