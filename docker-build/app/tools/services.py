"""Local service management (brew services on macOS, systemctl on Linux)."""
import platform
import subprocess


def manage_local_service(action: str, name: str) -> str:
    system = platform.system().lower()
    if system == "darwin":
        cmd = ["brew", "services", "list"] if action == "status" else ["brew", "services", action, name]
    else:
        cmd = ["sudo", "systemctl", action, name]
    res = subprocess.run(cmd, capture_output=True, text=True)
    return res.stdout + res.stderr
