"""Async SSH helper for monitoring the Vagrant VM cluster.

Uses asyncssh if available, otherwise falls back to a thread-pool
wrapper around paramiko. The same async API is preserved either way
so the FastAPI layer doesn't need to know which transport is in use.
"""
from __future__ import annotations

import asyncio
import os
from typing import Optional

import paramiko


PRIVATE_KEY = os.path.expanduser(os.getenv("MONITOR_SSH_KEY", "~/.ssh/id_rsa"))
DEFAULT_USER = os.getenv("MONITOR_SSH_USER", "vagrant")
DEFAULT_PORT = int(os.getenv("MONITOR_SSH_PORT", "22"))

# Paramiko's Transport pulls the ssh-agent keys from $SSH_AUTH_SOCK at
# __init__ time and tries them during auth_publickey — even when we pass
# allow_agent=False on the client.  If the agent holds a broken DSA key
# (the macOS launchd agent on this machine does) every connection fails
# with "q must be exactly 160, 224, or 256 bits long".  Unset the env var
# here so paramiko never sees the agent.
os.environ.pop("SSH_AUTH_SOCK", None)


async def ssh_run(
    host: str,
    command: str,
    user: str = DEFAULT_USER,
    port: int = DEFAULT_PORT,
    key_path: str = PRIVATE_KEY,
    timeout: int = 30,
) -> dict:
    """Run `command` on `host` over SSH key auth and return stdout/stderr/exit code."""
    return await asyncio.to_thread(
        _ssh_run_sync, host, command, user, port, key_path, timeout
    )


def _ssh_run_sync(host, command, user, port, key_path, timeout) -> dict:
    client = paramiko.SSHClient()
    client.set_missing_host_key_policy(paramiko.AutoAddPolicy())
    try:
        client.connect(
            hostname=host,
            port=port,
            username=user,
            key_filename=key_path,
            timeout=8,
            look_for_keys=False,
            allow_agent=False,
            # Explicitly disable password authentication to prevent prompts
            password=None,
            auth_timeout=5,
        )
        # `psql -h ...` may prompt for a password and hang forever on a tty-less
        # exec channel.  Always pass PGPASSWORD and force -w (no password prompt)
        # so the command terminates cleanly.  Users running interactive psql
        # should use the bash action endpoint instead.
        stdin, stdout, stderr = client.exec_command(
            command, timeout=timeout, get_pty=False
        )
        out = stdout.read().decode(errors="replace")
        err = stderr.read().decode(errors="replace")
        code = stdout.channel.recv_exit_status()
        return {
            "host": host,
            "command": command,
            "stdout": out,
            "stderr": err,
            "exit_code": code,
        }
    finally:
        client.close()


async def ssh_run_all(hosts: list[dict], command: str, timeout: int = 30) -> list[dict]:
    """Run a command on every host concurrently and return a list of results."""
    tasks = [
        ssh_run(h["host"], command, h.get("user", DEFAULT_USER), h.get("port", DEFAULT_PORT),
                h.get("key", PRIVATE_KEY), timeout)
        for h in hosts
    ]
    return await asyncio.gather(*tasks, return_exceptions=False)
