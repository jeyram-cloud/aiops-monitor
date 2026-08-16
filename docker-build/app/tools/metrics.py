"""Local system metrics via psutil."""
import psutil


def get_local_metrics() -> dict:
    cpu = psutil.cpu_percent(interval=1)
    mem = psutil.virtual_memory()
    disk = psutil.disk_usage("/")
    net = psutil.net_io_counters()
    return {
        "cpu_percent": cpu,
        "load_average": psutil.getloadavg(),
        "memory": {
            "total_gb": round(mem.total / 1024 ** 3, 2),
            "used_percent": mem.percent,
        },
        "disk": {
            "total_gb": round(disk.total / 1024 ** 3, 2),
            "used_percent": disk.percent,
        },
        "network": {
            "bytes_sent": net.bytes_sent,
            "bytes_recv": net.bytes_recv,
        },
        "processes": len(psutil.pids()),
    }
