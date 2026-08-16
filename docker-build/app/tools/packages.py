"""Local package management (brew on macOS, apt/yum/dnf on Linux)."""
import platform
import subprocess


def manage_local_package(action: str, name: str) -> str:
    system = platform.system().lower()
    if system == "darwin":
        cmd = ["brew", action, name]
    else:
        for pm in ("apt", "dnf", "yum"):
            try:
                subprocess.run([pm, "--version"], check=True, capture_output=True)
                verb = "install" if action == "install" else "remove" if action == "remove" else "update"
                cmd = [pm, "-y", verb, name]
                break
            except Exception:
                continue
        else:
            return "no supported package manager found"
    res = subprocess.run(cmd, capture_output=True, text=True)
    return res.stdout + res.stderr
