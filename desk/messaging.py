import json
import logging
import os
import re
import time
from datetime import datetime, timedelta, timezone
from urllib.error import HTTPError
from urllib.request import Request, urlopen

from .protocol import TOKEN
from .sms import SmsError
from .store import digest


logger = logging.getLogger(__name__)


def post(url, data, token=None):
    headers = {"Content-Type": "application/json"}
    if token:
        headers["Authorization"] = "Bearer " + token
    request = Request(url, json.dumps(data).encode(), headers, method="POST")
    try:
        with urlopen(request, timeout=12) as response:
            result = json.load(response)
    except HTTPError as error:
        error.close()
        raise SmsError(uncertain=error.code >= 500) from None
    except (OSError, ValueError):
        raise SmsError(uncertain=True) from None
    if not isinstance(result, dict):
        raise SmsError(uncertain=True)
    return result


class Telegram:
    def __init__(self, token, username):
        self.token = token
        self.username = username

    def link(self, token):
        return f"https://t.me/{self.username}?start={token}"

    def call(self, method, data):
        result = post(f"https://api.telegram.org/bot{self.token}/{method}", data)
        if not result.get("ok"):
            raise SmsError()
        return result["result"]

    def updates(self, offset):
        return self.call("getUpdates", {"offset": offset, "timeout": 5, "allowed_updates": ["message"]})

    def remind(self, chat, text, due, link):
        self.call("sendMessage", {"chat_id": chat, "text": f"Домашнее задание\n{text[:3700]}\nСдать до {due}\n{link}"})


class WhatsApp:
    def __init__(self, token, phone_id, code_template, reminder_template, language, version):
        self.token, self.phone_id = token, phone_id
        self.code_template, self.reminder_template = code_template, reminder_template
        self.language, self.version = language, version

    def send(self, phone, name, parameters, button=None):
        components = [{"type": "body", "parameters": [{"type": "text", "text": value} for value in parameters]}]
        if button:
            components.append({"type": "button", "sub_type": "url", "index": "0",
                               "parameters": [{"type": "text", "text": button}]})
        result = post(f"https://graph.facebook.com/{self.version}/{self.phone_id}/messages", {
            "messaging_product": "whatsapp", "to": phone.removeprefix("+"), "type": "template",
            "template": {"name": name, "language": {"code": self.language}, "components": components},
        }, self.token)
        if not result.get("messages"):
            raise SmsError(uncertain=True)

    def verify(self, phone, code):
        self.send(phone, self.code_template, [code], button=code)

    def remind(self, phone, text, due, link):
        excerpt = " ".join(text.split())[:600]
        self.send(phone, self.reminder_template, [excerpt, due, link])


class Messengers:
    def __init__(self, telegram=None, whatsapp=None, public_url=""):
        self.telegram, self.whatsapp = telegram, whatsapp
        self.public_url = public_url.rstrip("/")

    @classmethod
    def configured(cls):
        domain = os.environ.get("DESK_DOMAIN")
        public_url = os.environ.get("DESK_PUBLIC_URL") or ("https://" + domain if domain else "")
        token = os.environ.get("DESK_TELEGRAM_BOT_TOKEN")
        username = os.environ.get("DESK_TELEGRAM_BOT_NAME", "").removeprefix("@")
        telegram = Telegram(token, username) if token and re.fullmatch(r"[A-Za-z0-9_]{5,32}", username) and public_url else None
        values = [os.environ.get("DESK_WHATSAPP_" + name) for name in (
            "TOKEN", "PHONE_ID", "CODE_TEMPLATE", "REMINDER_TEMPLATE",
        )]
        whatsapp = WhatsApp(*values, os.environ.get("DESK_WHATSAPP_LANGUAGE", "ru"),
                            os.environ.get("DESK_WHATSAPP_API_VERSION", "v27.0")) if all(values) and public_url else None
        return cls(telegram, whatsapp, public_url)

    def remind(self, row):
        provider = self.telegram if row["reminder_channel"] == "telegram" else self.whatsapp
        chat = row["telegram_chat"] if row["reminder_channel"] == "telegram" else row["whatsapp_phone"]
        date = datetime.fromtimestamp(row["due"], timezone(timedelta(hours=3))).strftime("%d.%m.%Y %H:%M МСК")
        board = row["lesson"] or row["board"]
        text = row["text"] or "Условия в приложенном файле"
        provider.remind(chat, text, date, f"{self.public_url}/student/board/{board}?lesson=1")


def poll_telegram(store, bot):
    with store.connect() as db:
        cursor = db.execute("SELECT value FROM settings WHERE key='telegram_offset'").fetchone()
        offset = int(cursor["value"]) if cursor else 0
    updates = bot.updates(offset)
    with store.connect() as db:
        db.execute("BEGIN IMMEDIATE")
        db.execute("DELETE FROM telegram_enrollment WHERE expires<=?", (int(time.time()),))
        for update in updates:
            offset = max(offset, update["update_id"] + 1)
            message = update.get("message", {})
            chat = message.get("chat", {})
            text = message.get("text", "").split()
            if chat.get("type") != "private" or len(text) != 2 or text[0].split("@")[0] != "/start":
                continue
            if not TOKEN.fullmatch(text[1]) or type(chat.get("id")) is not int:
                continue
            row = db.execute("SELECT student FROM telegram_enrollment WHERE token=?", (digest(text[1]),)).fetchone()
            if row:
                owner = db.execute("SELECT id FROM students WHERE telegram_chat=?", (str(chat["id"]),)).fetchone()
                if not owner or owner["id"] == row["student"]:
                    db.execute("UPDATE students SET telegram_chat=?,reminder_channel='telegram' WHERE id=?",
                               (str(chat["id"]), row["student"]))
                    db.execute("DELETE FROM telegram_enrollment WHERE student=?", (row["student"],))
        db.execute("INSERT OR REPLACE INTO settings VALUES ('telegram_offset',?)", (str(offset),))
