#!/usr/bin/env python3
"""Link a newly created Telegram bot to the operator's private chat."""

import argparse
from getpass import getpass
import json
import re
import secrets
import shlex
import subprocess
import time

from monitor import telegram_api

INSTALL_BOT = """set -eu
umask 077
config=/etc/online-desk-bot
test -s "$config/config"
test -s /var/lib/desk-monitor-feed/data/status.json
test -s /etc/systemd/system/online-desk-bot.service
staged=$(mktemp "$config/.telegram.XXXXXX")
trap 'unlink "$staged" 2>/dev/null || true' EXIT
cat > "$staged"
mv "$staged" "$config/telegram.json"
systemctl daemon-reload
systemctl enable online-desk-bot.service
systemctl restart online-desk-bot.service
"""

INSTALL = """set -eu
umask 077
config=/etc/online-desk-monitor
test -f "$config/config"
systemctl is-enabled --quiet online-desk-monitor.timer
install -d -m 0755 /etc/systemd/system/online-desk-monitor.service.d
staged=$(mktemp "$config/.telegram.XXXXXX")
trap 'unlink "$staged" 2>/dev/null || true' EXIT
cat > "$staged"
mv "$staged" "$config/telegram.json"
printf '[Service]\\nLoadCredential=telegram:/etc/online-desk-monitor/telegram.json\\n' \
  > /etc/systemd/system/online-desk-monitor.service.d/telegram.conf
chmod 0644 /etc/systemd/system/online-desk-monitor.service.d/telegram.conf
systemctl daemon-reload
set -a
. "$config/config"
set +a
cd /usr/local/lib/online-desk-monitor
/usr/bin/python3 -B -c '
import json
from pathlib import Path
from monitor import telegram_api

config = json.loads(Path("/etc/online-desk-monitor/telegram.json").read_text())
is_host = "MONITOR_MODE=host" in Path("/etc/online-desk-monitor/config").read_text()
role = "сервер доски" if is_host else "внешняя проверка"
try:
    telegram_api(config["token"], "sendMessage", {
        "chat_id": config["chat_id"], "text": f"Мониторинг подключён · {role}",
    })
except Exception:
    raise SystemExit("Не удалось отправить тестовое уведомление.")
'
"""


def find_chat(token, username):
    challenge = secrets.token_urlsafe(18)
    print(f"Откройте https://t.me/{username}?start={challenge} и нажмите «Старт».")
    offset = 0
    deadline = time.monotonic() + 120
    while time.monotonic() < deadline:
        for update in telegram_api(token, "getUpdates", {"offset": offset, "timeout": 8}, timeout=12):
            offset = update["update_id"] + 1
            message = update.get("message", {})
            chat = message.get("chat", {})
            if chat.get("type") == "private" and message.get("text") == f"/start {challenge}":
                return chat["id"]
    raise SystemExit("Подтверждение в Telegram не получено.")


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("ssh_hosts", nargs="+")
    parser.add_argument("--bot", action="store_true", help="Pair a single interactive bot server")
    args = parser.parse_args()
    hosts = args.ssh_hosts
    if args.bot and len(hosts) != 1:
        parser.error("Specify one bot server")
    installer = INSTALL_BOT if args.bot else INSTALL
    token = getpass("Токен отдельного бота Telegram: ").strip()
    if not re.fullmatch(r"[0-9]+:[A-Za-z0-9_-]+", token):
        raise SystemExit("Проверьте формат токена.")
    try:
        username = telegram_api(token, "getMe", {})["username"]
        chat = find_chat(token, username)
    except (OSError, ValueError, KeyError):
        raise SystemExit("Telegram отклонил токен или бот занят другим приложением.") from None
    data = json.dumps({"token": token, "chat_id": chat}).encode()
    for host in hosts:
        installed = subprocess.run(
            ["ssh", "-o", "BatchMode=yes", "-o", "ConnectTimeout=8", "--", host, "bash -c " + shlex.quote(installer)],
            input=data, check=False, timeout=35,
        )
        if installed.returncode:
            raise SystemExit(f"Проверьте настройку на {host}.")
        print(f"Уведомления включены на {host}.")


if __name__ == "__main__":
    main()
