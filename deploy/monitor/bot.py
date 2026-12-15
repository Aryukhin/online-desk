"""Private Telegram console and resource alarms for Online Desk."""
from datetime import datetime
import http.client
import json
import os
from pathlib import Path
import time
from zoneinfo import ZoneInfo

if __package__:
    from . import feed, monitor
else:
    import feed
    import monitor

COMMANDS = {
    "status": "Доска и сервер · кратко",
    "server": "Ресурсы сервера доски",
    "site": "Доступность и сертификат",
    "alerts": "Активные предупреждения",
    "kz": "Ресурсы сервера бота",
    "help": "Команды и пороги",
}
LEVELS = ("В норме", "Предупреждение", "Критично")
MSK = ZoneInfo("Europe/Moscow")
TTL = 180
API_ERRORS = (OSError, ValueError, http.client.HTTPException)


def stamp(timestamp):
    return datetime.fromtimestamp(timestamp, MSK).strftime("%H:%M МСК")


def memory(mib):
    if mib >= 1024:
        return f"{mib / 1024:.1f} ГиБ".replace(".", ",")
    return f"{mib:.0f} МиБ"


def percent(value):
    return "—" if value is None else f"{value:.1f}%".replace(".0%", "%").replace(".", ",")


def resources(host):
    swap = host["swap_total_mib"]
    return {
        "CPU": percent(host["cpu_pct"]),
        "RAM": f'{memory(host["ram_mib"])} из {memory(host["ram_total_mib"])} свободно',
        "Диск": f'{percent(host["disk_pct"])} занято · {memory(host["disk_free_mib"])} свободно',
        "Swap": f'{memory(host["swap_mib"])} из {memory(swap)} занято' if swap else "отключён",
    }


def severity(value, warn, critical):
    return 2 if value >= critical else int(value >= warn)


def resource_levels(host):
    total = host["ram_total_mib"]
    levels = {
        "RAM": severity(-host["ram_mib"], -max(100, total * .15), -max(60, total * .08)),
        "Диск": severity(host["disk_pct"], 75, 90),
    }
    if host["cpu_pct"] is not None:
        levels["CPU"] = severity(host["cpu_pct"], 85, 95)
    swap = host["swap_total_mib"]
    levels["Swap"] = severity(100 * host["swap_mib"] / swap, 65, 85) if swap else 0
    return levels


def observe(state, key, level, value, timestamp, threshold=5):
    """Count only distinct consecutive observations. Persist unsent transitions."""
    item = state.setdefault("signals", {}).setdefault(key, {"level": 0, "last": 0})
    if timestamp <= item["last"]:
        return
    if timestamp - item["last"] > 100:
        item["count"] = item["critical"] = item["below"] = 0
    item.update(last=timestamp, value=value)
    active = item["level"]
    if not level:
        item["count"] = min(0, item.get("count", 0)) - 1
    else:
        item["count"] = max(0, item.get("count", 0)) + 1
    item["critical"] = item.get("critical", 0) + 1 if level == 2 else 0
    item["below"] = item.get("below", 0) + 1 if level == 1 else 0
    new = active
    if item["count"] <= -2:
        new = 0
    elif item["critical"] >= min(2, threshold):
        new = 2
    elif (active == 0 and item["count"] >= threshold) or (active == 2 and item["below"] >= 2):
        new = 1
    if new != active:
        item["level"] = new
        title = LEVELS[new] if new else "Восстановлено"
        message = f"<b>{title} · {key}</b>\n{value}\n<i>{stamp(timestamp)}</i>"
        pending = state.setdefault("pending", [])
        pending.append(message)
        del pending[:-40]


def check_host(state, label, host):
    lines = resources(host)
    for name, level in resource_levels(host).items():
        observe(state, f"{label} · {name}", level, lines[name], host["time"])


def fresh(host, now):
    return bool(host) and -15 <= now - host["time"] < TTL


def days_left(days):
    return f"{days:.1f}".replace(".0", "").replace(".", ",") + " дн."


def site_line(site):
    status = "Доступна" if site["ok"] else "Сбой проверки"
    return f'{status} · HTTP {site.get("http", "—")} · {site["ms"]} мс'


def check(state, now, ru, kz, site):
    state.update(ru=ru, kz=kz, site=site, checked=now)
    valid = fresh(ru, now)
    observe(state, "Связь с сервером доски", 0 if valid else 2,
            "Замеры поступают" if valid else "Нет свежих замеров более 3 минут", now, 1)
    if valid:
        check_host(state, "Доска", ru)
        observe(state, "Приложение на VPS", 0 if ru["local_ok"] else 2,
                "Отвечает" if ru["local_ok"] else "Нет ответа /health", ru["time"], 2)
    check_host(state, "Казахстан", kz)
    observe(state, "Сайт из Казахстана", 0 if site["ok"] else 2, site_line(site), now, 2)
    days = site.get("tls_days")
    if days is not None:
        observe(state, "Сертификат HTTPS", severity(-days, -14, -3), f"До истечения · {days_left(days)}", now, 2)


def snapshot(state, url):
    site = monitor.probe(url)
    now = int(time.time())
    kz = dict(monitor.read_host(state.get("kz", {})), time=now)
    try:
        ru = json.loads(feed.SNAPSHOT.read_text())
    except (ValueError, OSError):
        ru = state.get("ru")
    check(state, now, ru, kz, site)


def answer(command, state, now):
    ru, site = state.get("ru"), state["site"]
    live = fresh(ru, now)
    alerts = [(key, item) for key, item in state["signals"].items() if item["level"]]
    checked = stamp(state["checked"])
    if command in ("server", "kz"):
        host = ru if command == "server" else state["kz"]
        title = "Сервер доски" if command == "server" else "Казахстан · сервер бота"
        if not fresh(host, now):
            return f"<b>{title}</b>\nНет свежих замеров."
        lines = [f"<b>{title}</b>   ·   {stamp(host['time'])}", ""]
        lines.extend(f"<b>{name}</b>   {text}" for name, text in resources(host).items())
        return "\n".join(lines)
    if command == "site":
        local = ("отвечает" if ru["local_ok"] else "сбой") if live else "нет данных"
        days = site.get("tls_days")
        tls = f"{days_left(days)} до истечения" if days is not None else "нет данных"
        return (f"<b>Доска · HTTPS</b>   ·   {checked}\n\n"
                f"Из Казахстана   {site_line(site)}\nНа VPS   {local}\nСертификат   {tls}")
    if command == "alerts":
        lines = [f"<b>Предупреждения</b>   ·   {checked}"]
        for key, item in sorted(alerts, key=lambda pair: -pair[1]["level"]):
            lines.append(f"<b>{LEVELS[item['level']]} · {key}</b>\n{item['value']} · {stamp(item['last'])}")
        if not alerts:
            lines.append("Активных предупреждений нет.")
        return "\n\n".join(lines)
    if command == "status":
        lines = [f"<b>Доска</b>   ·   {checked}", site_line(site), ""]
        if live:
            if not ru["local_ok"]:
                lines.append("Приложение на VPS не отвечает")
            lines.extend([f"CPU   {percent(ru['cpu_pct'])}     ·     Диск   {percent(ru['disk_pct'])}",
                          f"RAM   {memory(ru['ram_mib'])} доступно"])
        else:
            lines.append("Сервер · нет свежих замеров")
        lines.append(f"Активных предупреждений · {len(alerts)}   /alerts" if alerts else "Нет активных предупреждений")
        return "\n".join(lines)
    return ("<b>Мониторинг доски</b>\n\n" +
            "\n".join(f"/{name}   {desc}" for name, desc in COMMANDS.items()) +
            "\n\n<b>Пороги · предупреждение / критично</b>\n"
            "Диск   75 / 90%     ·     CPU   85 / 95%\nSwap   65 / 85%\n"
            "RAM   осталось 15 / 8% или 100 / 60 МиБ\n"
            "HTTPS   осталось 14 / 3 дн.\n\n"
            "Ресурсы проверяю раз в минуту. Предупрежу после пяти замеров, "
            "при критическом значении — после двух. Сообщу, когда всё восстановится.")


def command_for(update, chat_id):
    message = update.get("message", {})
    chat = message.get("chat", {})
    if chat.get("type") != "private" or chat.get("id") != chat_id or message.get("from", {}).get("id") != chat_id:
        return None
    text = message.get("text", "")
    if text.startswith("/"):
        return text.split()[0][1:].split("@")[0].lower()
    return None


def save(state, path):
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(state, ensure_ascii=False))
    tmp.replace(path)


def register(api, chat_id):
    api("setMyCommands", {
        "scope": {"type": "chat", "chat_id": chat_id},
        "commands": [{"command": name, "description": desc} for name, desc in COMMANDS.items()],
    })


def process(api, chat_id, state, path, wait):
    def send(text):
        api("sendMessage", {"chat_id": chat_id, "text": text, "parse_mode": "HTML"})

    if state.get("pending"):
        send("\n\n".join(state["pending"][:8]))
        del state["pending"][:8]
        save(state, path)
    updates = api("getUpdates", {"offset": state.get("offset", 0), "timeout": wait,
                                 "allowed_updates": ["message"]}, timeout=wait + 6)
    for update in updates:
        command = command_for(update, chat_id)
        if command and time.time() - update["message"].get("date", 0) < 300:
            send(answer(command, state, int(time.time())))
        state["offset"] = update["update_id"] + 1
        save(state, path)


def next_check(last):
    # The source timer runs at :00. Allow the checks and SSH transfer to finish.
    target = last // 60 * 60 + 80
    return target + 60 if target - last < 45 else target


def main():
    config = monitor.telegram_settings()
    chat_id = config["chat_id"]
    path = Path(os.environ["STATE_DIRECTORY"]) / "state.json"
    state = json.loads(path.read_text()) if path.exists() else {}

    def api(*args, **kwargs):
        return monitor.telegram_api(config["token"], *args, **kwargs)

    register_at = 0
    last = state.get("checked", 0)
    due = next_check(last) if last <= time.time() else 0
    while True:
        if time.time() >= due:
            snapshot(state, os.environ["MONITOR_URL"])
            save(state, path)
            due = next_check(state["checked"])
        if time.time() >= register_at:
            try:
                register(api, chat_id)
                register_at = float("inf")
                print("Меню Telegram настроено.", flush=True)
            except API_ERRORS:
                print("Не удалось обновить меню. Повтор через минуту.", flush=True)
                register_at = time.time() + 60
        try:
            process(api, chat_id, state, path, max(1, min(20, int(due - time.time()))))
        except API_ERRORS as exc:
            print(f"Ошибка Telegram ({type(exc).__name__}). Повтор через 10 с.", flush=True)
            time.sleep(10)


if __name__ == "__main__":
    main()
