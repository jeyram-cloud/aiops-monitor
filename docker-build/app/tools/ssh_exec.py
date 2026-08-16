"""Remote command execution over SSH using paramiko."""
import paramiko


def run_remote_command(host: str, user: str, password: str, command: str, port: int = 22) -> str:
    client = paramiko.SSHClient()
    client.set_missing_host_key_policy(paramiko.AutoAddPolicy())
    try:
        client.connect(host, port=port, username=user, password=password, timeout=10)
        stdin, stdout, stderr = client.exec_command(command, timeout=60)
        out = stdout.read().decode(errors="replace")
        err = stderr.read().decode(errors="replace")
        return out if out else err
    finally:
        client.close()
