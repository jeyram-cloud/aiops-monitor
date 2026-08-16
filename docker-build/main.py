"""AI Ops MCP Server — exposes Linux/DB monitoring & automation tools to AI agents."""
from fastapi import FastAPI, HTTPException
from fastapi.responses import HTMLResponse, JSONResponse
from pydantic import BaseModel
from typing import Optional

from app.tools.ssh_exec import run_remote_command
from app.tools.metrics import get_local_metrics
from app.tools.db_monitor import (
    check_oracle_health,
    check_redis_health,
    check_mongo_health,
    run_db_query,
)
from app.tools.logs import read_log_file
from app.tools.fs import read_remote_file
from app.tools.packages import manage_local_package
from app.tools.services import manage_local_service
from app.tools.automation import run_automation_task

app = FastAPI(
    title="AI Ops MCP Server",
    version="1.0.0",
    description="MCP server exposing Linux server + Oracle/Redis/MongoDB monitoring & automation to AI agents.",
)


class SSHRequest(BaseModel):
    host: str
    user: str
    password: str
    command: str
    port: int = 22


class OracleRequest(BaseModel):
    host: str
    port: int = 1521
    user: str
    password: str
    service_name: str
    query: Optional[str] = None


class RedisRequest(BaseModel):
    host: str
    port: int = 6379
    password: Optional[str] = None
    query: Optional[str] = None


class MongoRequest(BaseModel):
    host: str
    port: int = 27017
    user: Optional[str] = None
    password: Optional[str] = None
    database: Optional[str] = None
    query: Optional[str] = None


class LogRequest(BaseModel):
    host: str
    user: str
    password: str
    path: str
    lines: int = 100


class FileRequest(BaseModel):
    host: str
    user: str
    password: str
    path: str


class PackageRequest(BaseModel):
    action: str  # install | remove | update
    name: str


class ServiceRequest(BaseModel):
    action: str  # start | stop | restart | status
    name: str


class AutomationRequest(BaseModel):
    task: str
    params: dict = {}


# 1. Remote Command Execution (SSH)
@app.post("/mcp/ssh/exec")
def mcp_ssh_exec(req: SSHRequest):
    return {"output": run_remote_command(req.host, req.user, req.password, req.command, req.port)}


# 2. System Metrics
@app.get("/mcp/metrics")
def mcp_metrics():
    return get_local_metrics()


# 3. Database Monitoring
@app.post("/mcp/db/oracle")
def mcp_db_oracle(req: OracleRequest):
    if req.query:
        return {"result": run_db_query("oracle", req.dict())}
    return check_oracle_health(req.host, req.port, req.user, req.password, req.service_name)


@app.post("/mcp/db/redis")
def mcp_db_redis(req: RedisRequest):
    if req.query:
        return {"result": run_db_query("redis", req.dict())}
    return check_redis_health(req.host, req.port, req.password)


@app.post("/mcp/db/mongo")
def mcp_db_mongo(req: MongoRequest):
    if req.query:
        return {"result": run_db_query("mongo", req.dict())}
    return check_mongo_health(req.host, req.port, req.user, req.password, req.database)


# 4. Log Collection
@app.post("/mcp/logs/read")
def mcp_logs_read(req: LogRequest):
    return {"lines": read_log_file(req.host, req.user, req.password, req.path, req.lines)}


# 5. File System Access
@app.post("/mcp/fs/read")
def mcp_fs_read(req: FileRequest):
    return {"content": read_remote_file(req.host, req.user, req.password, req.path)}


# 6. Package Manager
@app.post("/mcp/packages")
def mcp_packages(req: PackageRequest):
    return {"result": manage_local_package(req.action, req.name)}


# 7. Service Management
@app.post("/mcp/services")
def mcp_services(req: ServiceRequest):
    return {"result": manage_local_service(req.action, req.name)}


# 8. Custom Task Automation
@app.post("/mcp/automate")
def mcp_automate(req: AutomationRequest):
    return run_automation_task(req.task, req.params)


@app.get("/", response_class=JSONResponse)
def root():
    return {
        "name": "AI Ops MCP Server",
        "version": "1.0.0",
        "endpoints": [
            "/mcp/ssh/exec", "/mcp/metrics",
            "/mcp/db/oracle", "/mcp/db/redis", "/mcp/db/mongo",
            "/mcp/logs/read", "/mcp/fs/read",
            "/mcp/packages", "/mcp/services", "/mcp/automate",
        ],
        "ui": "/ui",
    }


INDEX_HTML = """<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="utf-8">
<title>AI Ops MCP Server</title>
<style>
  body { font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", sans-serif;
         background: #0f172a; color: #e2e8f0; margin: 0; padding: 24px; }
  h1 { color: #38bdf8; margin: 0 0 4px; }
  .sub { color: #94a3b8; margin-bottom: 24px; }
  .grid { display: grid; grid-template-columns: repeat(auto-fit, minmax(320px, 1fr)); gap: 16px; }
  .card { background: #1e293b; border: 1px solid #334155; border-radius: 10px; padding: 16px; }
  .card h3 { margin: 0 0 8px; color: #f1f5f9; font-size: 14px; }
  .card p  { margin: 0 0 12px; color: #94a3b8; font-size: 12px; }
  input, textarea, select {
      width: 100%; box-sizing: border-box; padding: 8px; margin-bottom: 8px;
      background: #0f172a; color: #e2e8f0; border: 1px solid #475569; border-radius: 6px;
      font-family: ui-monospace, monospace; font-size: 12px;
  }
  textarea { min-height: 80px; }
  button { background: #38bdf8; color: #0f172a; border: 0; padding: 8px 14px;
           border-radius: 6px; font-weight: 600; cursor: pointer; }
  button:hover { background: #0ea5e9; }
  pre { background: #020617; border: 1px solid #334155; border-radius: 6px;
        padding: 12px; max-height: 280px; overflow: auto; font-size: 11px;
        color: #a7f3d0; white-space: pre-wrap; word-break: break-word; }
  .row { display: flex; gap: 8px; }
  .row > * { flex: 1; }
</style>
</head>
<body>
<h1>AI Ops MCP Server</h1>
<div class="sub">Interactive UI — runs entirely offline, no external dependencies.</div>

<div class="grid">
  <div class="card">
    <h3>GET /mcp/metrics</h3>
    <p>Local CPU / memory / disk / network / load / processes.</p>
    <button onclick="call('GET','/mcp/metrics',{})">Run</button>
  </div>

  <div class="card">
    <h3>POST /mcp/ssh/exec</h3>
    <p>Run command on remote host over SSH.</p>
    <div class="row"><input id="ssh_host" placeholder="host (e.g. 10.0.0.5)"></div>
    <div class="row"><input id="ssh_user" placeholder="user"><input id="ssh_pass" type="password" placeholder="password"></div>
    <div class="row"><input id="ssh_port" placeholder="port (default 22)" value="22"></div>
    <input id="ssh_cmd" placeholder="command (e.g. uptime)">
    <button onclick="sshExec()">Run</button>
  </div>

  <div class="card">
    <h3>POST /mcp/db/oracle</h3>
    <p>Check Oracle health.</p>
    <div class="row"><input id="ora_user" placeholder="user"><input id="ora_pass" type="password" placeholder="password"></div>
    <div class="row"><input id="ora_host" placeholder="host"><input id="ora_port" placeholder="port" value="1521"></div>
    <input id="ora_service" placeholder="service name (e.g. ORCLPDB1)">
    <button onclick="db('oracle')">Check</button>
  </div>

  <div class="card">
    <h3>POST /mcp/db/redis</h3>
    <p>Check Redis health.</p>
    <div class="row"><input id="redis_host" placeholder="host"><input id="redis_port" placeholder="port" value="6379"></div>
    <input id="redis_pass" type="password" placeholder="password (optional)">
    <button onclick="db('redis')">Check</button>
  </div>

  <div class="card">
    <h3>POST /mcp/db/mongo</h3>
    <p>Check MongoDB health.</p>
    <div class="row"><input id="mongo_host" placeholder="host"><input id="mongo_port" placeholder="port" value="27017"></div>
    <input id="mongo_user" placeholder="user (optional)">
    <input id="mongo_pass" type="password" placeholder="password (optional)">
    <button onclick="db('mongo')">Check</button>
  </div>

  <div class="card">
    <h3>POST /mcp/logs/read</h3>
    <p>Tail a remote log file.</p>
    <div class="row"><input id="log_host" placeholder="host"><input id="log_user" placeholder="user"><input id="log_pass" type="password" placeholder="password"></div>
    <input id="log_path" placeholder="/var/log/syslog">
    <div class="row"><input id="log_lines" placeholder="lines" value="100"></div>
    <button onclick="readLog()">Read</button>
  </div>

  <div class="card">
    <h3>POST /mcp/fs/read</h3>
    <p>Read remote file.</p>
    <div class="row"><input id="fs_host" placeholder="host"><input id="fs_user" placeholder="user"><input id="fs_pass" type="password" placeholder="password"></div>
    <input id="fs_path" placeholder="/etc/hosts">
    <button onclick="readFs()">Read</button>
  </div>

  <div class="card">
    <h3>POST /mcp/packages</h3>
    <p>install / remove / update a package (brew/apt/dnf/yum).</p>
    <div class="row">
      <select id="pkg_action"><option>install</option><option>remove</option><option>update</option></select>
      <input id="pkg_name" placeholder="package name">
    </div>
    <button onclick="pkg()">Run</button>
  </div>

  <div class="card">
    <h3>POST /mcp/services</h3>
    <p>start / stop / restart / status.</p>
    <div class="row">
      <select id="svc_action"><option>status</option><option>start</option><option>stop</option><option>restart</option></select>
      <input id="svc_name" placeholder="service name">
    </div>
    <button onclick="svc()">Run</button>
  </div>

  <div class="card">
    <h3>POST /mcp/automate</h3>
    <p>High-level automation task.</p>
    <textarea id="auto_task" placeholder='{"task":"install_postgres","version":"16"}'></textarea>
    <button onclick="automate()">Run</button>
  </div>
</div>

<h3 style="margin-top:24px;color:#f1f5f9;">Response</h3>
<pre id="out">Click any button above to invoke an endpoint.</pre>

<script>
async function call(method, path, body) {
  const out = document.getElementById('out');
  out.textContent = `> ${method} ${path}\\n` + JSON.stringify(body, null, 2) + "\\n\\nWorking...`;
  try {
    const r = await fetch(path, {method, headers:{'Content-Type':'application/json'}, body: method==='GET' ? undefined : JSON.stringify(body)});
    const text = await r.text();
    out.textContent = `< ${r.status} ${r.statusText}\\n\\n` + text;
  } catch (e) {
    out.textContent = "ERROR: " + e;
  }
}
function sshExec(){
  const port = document.getElementById('ssh_port').value;
  call('POST','/mcp/ssh/exec',{
    host: document.getElementById('ssh_host').value,
    user: document.getElementById('ssh_user').value,
    password: document.getElementById('ssh_pass').value,
    port: port ? parseInt(port) : 22,
    command: document.getElementById('ssh_cmd').value
  });
}
function db(kind){
  const map = {
    oracle: ()=>({user:v('ora_user'), password:v('ora_pass'), host:v('ora_host'), port:parseInt(v('ora_port')||'1521'), service_name:v('ora_service')}),
    redis:  ()=>({host:v('redis_host'), port:parseInt(v('redis_port')||'6379'), password:v('redis_pass')||null}),
    mongo:  ()=>({host:v('mongo_host'), port:parseInt(v('mongo_port')||'27017'), user:v('mongo_user')||null, password:v('mongo_pass')||null})
  };
  call('POST','/mcp/db/'+kind, map[kind]());
}
function readLog(){
  call('POST','/mcp/logs/read',{
    host:v('log_host'), user:v('log_user'), password:v('log_pass'),
    path:v('log_path'), lines:parseInt(v('log_lines')||'100')
  });
}
function readFs(){
  call('POST','/mcp/fs/read',{host:v('fs_host'), user:v('fs_user'), password:v('fs_pass'), path:v('fs_path')});
}
function pkg(){ call('POST','/mcp/packages',{action:v('pkg_action'), package:v('pkg_name')}); }
function svc(){ call('POST','/mcp/services',{action:v('svc_action'), service:v('svc_name')}); }
function automate(){
  try { call('POST','/mcp/automate', JSON.parse(v('auto_task'))); }
  catch(e){ document.getElementById('out').textContent="Invalid JSON: "+e; }
}
function v(id){ return document.getElementById(id).value; }
</script>
</body>
</html>"""


@app.get("/ui", response_class=HTMLResponse, include_in_schema=False)
async def index():
    return HTMLResponse(INDEX_HTML)


if __name__ == "__main__":
    import uvicorn
    uvicorn.run(app, host="0.0.0.0", port=8000)
