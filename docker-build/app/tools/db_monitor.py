"""Database health checks for Oracle, Redis, and MongoDB."""
import oracledb
import redis
from pymongo import MongoClient
from pymongo.errors import PyMongoError


def check_oracle_health(host: str, port: int, user: str, password: str, service_name: str) -> dict:
    try:
        dsn = oracledb.makedsn(host, port, service_name=service_name)
        with oracledb.connect(user=user, password=password, dsn=dsn) as conn:
            with conn.cursor() as cur:
                cur.execute("SELECT BANNER, VERSION_BANNER FROM V$VERSION WHERE ROWNUM=1")
                row = cur.fetchone()
                cur.execute("SELECT COUNT(*) FROM V$SESSION")
                sessions = cur.fetchone()[0]
        return {"status": "ok", "version": row[1] if row else None, "active_sessions": sessions}
    except Exception as e:
        return {"status": "error", "error": str(e)}


def check_redis_health(host: str, port: int = 6379, password: str = None) -> dict:
    try:
        r = redis.Redis(host=host, port=port, password=password, socket_timeout=5)
        info = r.info()
        return {
            "status": "ok",
            "version": info.get("redis_version"),
            "connected_clients": info.get("connected_clients"),
            "used_memory_mb": round(info.get("used_memory", 0) / 1024 ** 2, 2),
            "uptime_seconds": info.get("uptime_in_seconds"),
        }
    except Exception as e:
        return {"status": "error", "error": str(e)}


def check_mongo_health(host: str, port: int = 27017, user: str = None, password: str = None, database: str = None) -> dict:
    try:
        if user and password:
            uri = f"mongodb://{user}:{password}@{host}:{port}/"
        else:
            uri = f"mongodb://{host}:{port}/"
        client = MongoClient(uri, serverSelectionTimeoutMS=5000)
        info = client.server_info()
        dbs = client.list_database_names()
        return {
            "status": "ok",
            "version": info.get("version"),
            "databases": dbs if not database else [database],
        }
    except PyMongoError as e:
        return {"status": "error", "error": str(e)}


def run_db_query(db_type: str, params: dict) -> dict:
    if db_type == "oracle":
        return check_oracle_health(params["host"], params["port"], params["user"], params["password"], params["service_name"])
    if db_type == "redis":
        return check_redis_health(params["host"], params["port"], params.get("password"))
    if db_type == "mongo":
        return check_mongo_health(params["host"], params["port"], params.get("user"), params.get("password"), params.get("database"))
    return {"error": f"unsupported db type: {db_type}"}
