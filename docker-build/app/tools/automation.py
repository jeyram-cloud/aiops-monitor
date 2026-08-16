"""High-level task automation: install PG, configure Redis, deploy FastAPI, etc."""
import platform
import subprocess


TASKS = {
    "install_postgres_16": lambda params: _shell(
        "brew install postgresql@16 && brew services start postgresql@16"
        if platform.system() == "Darwin" else
        "sudo apt-get update && sudo apt-get install -y postgresql-16"
    ),
    "configure_redis_sentinel": lambda params: _shell(
        "brew install redis && brew services start redis"
    ),
    "install_oracle_client": lambda params: _shell(
        "brew install instantclient-basic instantclient-sqlplus"
    ),
    "create_linux_user": lambda params: _shell(
        f"sudo useradd -m {params.get('username', 'newuser')}"
    ),
    "deploy_fastapi_app": lambda params: _shell(
        f"cd {params.get('path', '~')} && pip install -r requirements.txt && "
        f"nohup uvicorn {params.get('module', 'main:app')} --host 0.0.0.0 "
        f"--port {params.get('port', 8000)} &"
    ),
}


def _shell(cmd: str) -> str:
    res = subprocess.run(cmd, shell=True, capture_output=True, text=True)
    return res.stdout + res.stderr


def run_automation_task(task: str, params: dict) -> dict:
    if task not in TASKS:
        return {"status": "error", "error": f"unknown task '{task}'. Available: {list(TASKS)}"}
    try:
        return {"status": "ok", "output": TASKS[task](params)}
    except Exception as e:
        return {"status": "error", "error": str(e)}
