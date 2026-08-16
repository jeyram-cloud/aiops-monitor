"""Remote file system read via SSH."""
from app.tools.ssh_exec import run_remote_command


def read_remote_file(host: str, user: str, password: str, path: str) -> str:
    cmd = f"cat {path}"
    return run_remote_command(host, user, password, cmd)
