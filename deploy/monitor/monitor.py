#!/usr/bin/env python3
"""Collect a bounded history of server and site health using only the standard library."""

import argparse
from contextlib import closing
import http.client
import json
import os
from pathlib import Path
import socket
import sqlite3
import ssl
import subprocess
import time
from urllib.parse import urlsplit
from urllib.request import Request, urlopen

RETAIN_SECONDS = 7 * 86400
MIB = 1024 * 1024


def probe(url):
    target = urlsplit(url)
    local = target.scheme == "http" and target.hostname in {"127.0.0.1", "::1"}
    if not (target.scheme == "https" or local) or not target.hostname or target.username or target.password:
        raise ValueError("Use an HTTPS URL or loopback HTTP without credentials")
    started = time.monotonic()
    state = {"ok": False}
    connection = http.client.HTTPConnection if local else http.client.HTTPSConnection
    conn = connection(target.hostname, target.port, timeout=6)
    try:
        conn.connect()
        cert = None if local else conn.sock.getpeercert()
        if cert and cert.get("notAfter"):
            state["tls_days"] = round((ssl.cert_time_to_seconds(cert["notAfter"]) - time.time()) / 86400, 1)
        path = target.path or "/"
        if target.query:
            path += "?" + target.query
        conn.request("GET", path, headers={"User-Agent": "online-desk-monitor/1"})
        response = conn.getresponse()
        body = response.read(4096)
        state["http"] = response.status
        if response.status == 200:
            state["ok"] = json.loads(body) == {"status": "ok"}
    except (OSError, http.client.HTTPException, ValueError):
        pass
    finally:
        conn.close()
    state["ms"] = round((time.monotonic() - started) * 1000)
    return state


def read_host(previous):
    memory = {}
    for line in Path("/proc/meminfo").read_text().splitlines():
        key, value = line.split(":", 1)
        memory[key] = int(value.split()[0])
    with Path("/proc/stat").open() as stream:
        fields = list(map(int, stream.readline().split()[1:9]))
    idle = fields[3] + fields[4]
    active = sum(fields) - idle
    total = active + idle
    delta = total - previous.get("cpu_total", total)
    cpu = None
    if delta > 0:
        cpu = round(100 * max(0, min(delta, active - previous.get("cpu_active", active))) / delta, 1)
    disk = os.statvfs(os.environ.get("MONITOR_DISK_PATH", "/"))
    used = disk.f_blocks - disk.f_bfree
    used_percent = round(100 * used / max(1, used + disk.f_bavail), 1)
    return {
        "ram_total_mib": round(memory["MemTotal"] / 1024, 1),
        "swap_total_mib": round(memory["SwapTotal"] / 1024, 1),
        "ram_mib": round(memory["MemAvailable"] / 1024, 1),
        "swap_mib": round((memory["SwapTotal"] - memory["SwapFree"]) / 1024, 1),
        "disk_pct": used_percent,
        "disk_free_mib": round(disk.f_bavail * disk.f_frsize / MIB),
        "cpu_pct": cpu, "cpu_total": total, "cpu_active": active,
    }


def conditions(metrics, mode):
    flags = {"Сайт недоступен": (not metrics["ok"], 2)}
    if mode == "host":
        flags.update({
            "Доска не отвечает на VPS": (not metrics["local_ok"], 2),
            "Доступно менее 100 МиБ RAM": (metrics["ram_mib"] < 100, 5),
            "Диск заполнен на 85% и более": (metrics["disk_pct"] >= 85, 5),
            "CPU загружен на 90% и более": ((metrics["cpu_pct"] or 0) >= 90, 5),
        })
    elif "tls_days" in metrics:
        flags["Сертификат истекает менее чем через 14 дней"] = (metrics["tls_days"] < 14, 2)
    return flags


def advance_alert(previous, failed, threshold):
    active, streak = previous
    if failed:
        streak = max(0, streak) + 1
        return active or streak >= threshold, min(streak, threshold)
    streak = min(0, streak) - 1
    return active and streak > -2, max(streak, -2)


class TelegramRelay(http.client.HTTPSConnection):
    def __init__(self, port, timeout):
        super().__init__("api.telegram.org", timeout=timeout)
        self.relay_port = port

    def connect(self):
        raw = socket.create_connection(("127.0.0.1", self.relay_port), timeout=self.timeout)
        try:
            self.sock = ssl.create_default_context().wrap_socket(raw, server_hostname=self.host)
        except BaseException:
            raw.close()
            raise


def telegram_api(token, method, data, timeout=6):
    path = f"/bot{token}/{method}"
    payload = json.dumps(data).encode()
    headers = {"Content-Type": "application/json"}
    relay = os.environ.get("MONITOR_TELEGRAM_RELAY_PORT")
    if relay:
        with closing(TelegramRelay(int(relay), timeout)) as connection:
            connection.request("POST", path, body=payload, headers=headers)
            result = json.load(connection.getresponse())
    else:
        req = Request("https://api.telegram.org" + path, data=payload, headers=headers)
        with urlopen(req, timeout=timeout) as resp:
            result = json.load(resp)
    if not result.get("ok"):
        raise ValueError("Telegram rejected the request")
    return result["result"]


def telegram_settings():
    directory = os.environ.get("CREDENTIALS_DIRECTORY")
    if not directory:
        return None
    settings = Path(directory) / "telegram"
    return json.loads(settings.read_text()) if settings.is_file() else None


def setup_database(db):
    db.executescript("""
        CREATE TABLE IF NOT EXISTS samples (time INTEGER PRIMARY KEY, data TEXT NOT NULL);
        CREATE TABLE IF NOT EXISTS alerts (key TEXT PRIMARY KEY, active INTEGER NOT NULL, streak INTEGER NOT NULL);
        CREATE TABLE IF NOT EXISTS outbox (id INTEGER PRIMARY KEY, time INTEGER NOT NULL, text TEXT NOT NULL);
    """)


def collect(path, mode, url):
    now = int(time.time())
    label = "Сервер доски" if mode == "host" else "Внешняя проверка"
    config = telegram_settings()
    with closing(sqlite3.connect(path, timeout=4)) as db, db:
        setup_database(db)
        previous = db.execute("SELECT data FROM samples ORDER BY time DESC LIMIT 1").fetchone()
        metrics = probe(url)
        if mode == "host":
            metrics.update(read_host(json.loads(previous[0]) if previous else {}))
            metrics["local_ok"] = probe(os.environ.get("MONITOR_LOCAL_URL", "http://127.0.0.1:8000/health"))["ok"]
        logs = []
        for key, (failed, threshold) in conditions(metrics, mode).items():
            old = db.execute("SELECT active,streak FROM alerts WHERE key=?", (key,)).fetchone() or (False, 0)
            active, streak = advance_alert(old, failed, threshold)
            db.execute("INSERT OR REPLACE INTO alerts VALUES (?,?,?)", (key, active, streak))
            if active != bool(old[0]):
                prefix = "Сбой" if active else "Восстановлено"
                logs.append(f"{prefix} · {label} · {key}")
        for message in logs:
            print(message, flush=True)
            if config:
                db.execute("INSERT INTO outbox (time,text) VALUES (?,?)", (now, message))
        db.execute("INSERT OR REPLACE INTO samples VALUES (?,?)", (now, json.dumps(metrics)))
        db.execute("DELETE FROM samples WHERE time<?", (now - RETAIN_SECONDS,))
        db.execute("DELETE FROM outbox WHERE time<?", (now - 86400,))
        db.commit()
        print(json.dumps(metrics, ensure_ascii=False), flush=True)
        if config:
            pending = db.execute("SELECT id,text FROM outbox ORDER BY id LIMIT 1").fetchone()
            if pending:
                try:
                    telegram_api(config["token"], "sendMessage", {"chat_id": config["chat_id"], "text": pending[1]})
                except (OSError, ValueError, http.client.HTTPException):
                    print("Не удалось отправить уведомление. Повтор при следующей проверке.", flush=True)
                else:
                    db.execute("DELETE FROM outbox WHERE id=?", (pending[0],))

    if mode == "host" and os.environ.get("MONITOR_FEED_HOST"):
        if __package__:
            from .feed import publish
        else:
            from feed import publish
        try:
            publish(metrics, now)
        except (OSError, subprocess.SubprocessError):
            print("Не удалось передать замер боту. Локальная история сохранена.", flush=True)


def report(path, hours):
    if not path.is_file():
        raise SystemExit("Замеры ещё не собраны.")
    with closing(sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True)) as db:
        since = int(time.time()) - hours * 3600
        rows = db.execute("SELECT time,data FROM samples WHERE time>=? ORDER BY time", (since,))
        samples = [{"time": timestamp, **json.loads(data)} for timestamp, data in rows]
        alerts = [row[0] for row in db.execute("SELECT key FROM alerts WHERE active=1 ORDER BY key")]
    print(json.dumps({"samples": samples, "alerts": alerts}, ensure_ascii=False))


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("command", choices=["collect", "report"])
    parser.add_argument("--hours", type=int, choices=[1, 6, 24, 168], default=1)
    args = parser.parse_args()
    state = Path(os.environ.get("STATE_DIRECTORY", "/var/lib/online-desk-monitor")) / "samples.sqlite3"
    if args.command == "collect":
        mode = os.environ["MONITOR_MODE"]
        if mode not in {"host", "external"}:
            raise ValueError("MONITOR_MODE must be host or external")
        collect(state, mode, os.environ["MONITOR_URL"])
    else:
        report(state, args.hours)


if __name__ == "__main__":
    main()
