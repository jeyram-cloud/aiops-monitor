"""Remote log file reading via SSH."""
from app.tools.ssh_exec import run_remote_command


def read_log_file(host: str, user: str, password: str, path: str, lines: int = 100) -> list:
    cmd = f"tail -n {lines} {path}"
    out = run_remote_command(host, user, password, cmd)
    return out.splitlines()
