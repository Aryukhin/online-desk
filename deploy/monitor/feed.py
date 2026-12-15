"""Transfer only the latest resource sample to the bot over restricted SSH."""
import json
import math
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import time

SNAPSHOT = Path("/var/lib/desk-monitor-feed/data/status.json")
FIELDS = ("ram_mib", "ram_total_mib", "swap_mib", "swap_total_mib", "disk_pct",
          "disk_free_mib", "cpu_pct", "local_ok")


def validate(data, now):
    if not isinstance(data, dict) or data.keys() != {"time", *FIELDS}:
        raise ValueError("Invalid fields")
    if type(data["time"]) is not int or not now - 120 <= data["time"] <= now + 15:
        raise ValueError("Invalid timestamp")
    if type(data["local_ok"]) is not bool:
        raise ValueError("Invalid health")
    for name in FIELDS:
        value = data[name]
        if name == "local_ok" or (name == "cpu_pct" and value is None):
            continue
        upper = 100 if name.endswith("_pct") else 10**12
        if type(value) not in (int, float) or not 0 <= value <= upper or not math.isfinite(value):
            raise ValueError("Invalid metric")
    if not data["ram_total_mib"] or data["ram_mib"] > data["ram_total_mib"] or data["swap_mib"] > data["swap_total_mib"]:
        raise ValueError("Invalid memory")
    return data


def receive(stream, path=SNAPSHOT):
    raw = stream.read(4097)
    if len(raw) > 4096:
        raise ValueError("Oversized sample")
    sample = validate(json.loads(raw), time.time())
    with tempfile.NamedTemporaryFile(dir=path.parent, mode="w", delete=False) as tmp:
        json.dump(sample, tmp)
        os.fchmod(tmp.fileno(), 0o640)
    os.replace(tmp.name, path)


def publish(metrics, timestamp):
    creds = Path(os.environ["CREDENTIALS_DIRECTORY"])
    payload = {key: metrics[key] for key in FIELDS}
    payload["time"] = timestamp
    subprocess.run([
        "/usr/bin/ssh", "-F", "/dev/null", "-T", "-oBatchMode=yes", "-oIdentitiesOnly=yes",
        "-oStrictHostKeyChecking=yes", "-oHostKeyAlias=desk-monitor-feed",
        "-oUserKnownHostsFile=" + str(creds / "feed_known_hosts"),
        "-oGlobalKnownHostsFile=/dev/null", "-oConnectTimeout=5",
        "-i", str(creds / "feed_key"), "-p", os.environ["MONITOR_FEED_PORT"],
        "desk-monitor-feed@" + os.environ["MONITOR_FEED_HOST"],
    ], input=json.dumps(payload).encode(), timeout=9, check=True, stdout=subprocess.DEVNULL)


if __name__ == "__main__":
    try:
        receive(sys.stdin.buffer)
    except (ValueError, RecursionError, OSError):
        raise SystemExit("Sample rejected") from None
