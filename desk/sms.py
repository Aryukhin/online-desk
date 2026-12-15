import json
import logging
import os
import time
from urllib.parse import urlencode
from urllib.request import urlopen


REMINDER_LEAD = 24 * 3600
CLAIM_TIMEOUT = 300
logger = logging.getLogger(__name__)


class SmsError(Exception):
    def __init__(self, uncertain=False):
        super().__init__("SMS gateway error")
        self.uncertain = uncertain


class SmsRu:
    def __init__(self, api_key, sender=None):
        self.api_key = api_key
        self.sender = sender

    @classmethod
    def configured(cls):
        key = os.environ.get("DESK_SMS_API_ID")
        return cls(key, os.environ.get("DESK_SMS_SENDER")) if key else None

    def __call__(self, phone, message):
        recipient = phone.removeprefix("+")
        params = {"api_id": self.api_key, "to": recipient, "msg": message, "json": 1}
        if self.sender:
            params["from"] = self.sender
        try:
            with urlopen("https://sms.ru/sms/send", data=urlencode(params).encode(), timeout=6) as response:
                document = json.loads(response.read(65536))
            if document["status"] == "ERROR":
                raise SmsError()
            result = document["sms"][recipient]
            if result["status"] == "ERROR":
                raise SmsError()
            if result["status_code"] != 100 or not result.get("sms_id"):
                raise SmsError(uncertain=True)
        except (OSError, ValueError, KeyError, TypeError) as error:
            raise SmsError(uncertain=True) from error


def send_reminders(store, send_sms=None, now=None, messengers=None):
    """Claim each eligible reminder before contacting the provider."""
    sent = 0
    fixed_time = now
    while True:
        now = int(time.time()) if fixed_time is None else fixed_time
        with store.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            db.execute("UPDATE homework SET reminder='unknown' WHERE reminder='sending' AND claim_at<=?",
                       (now - CLAIM_TIMEOUT,))
            row = db.execute(
                """SELECT h.*,s.phone,s.reminder_channel,s.telegram_chat,s.whatsapp_phone FROM homework h
                   JOIN board_students a ON a.board=h.board AND a.student=h.student
                   JOIN students s ON s.id=h.student
                   WHERE h.reminder='pending' AND h.completed=0 AND h.due>? AND h.due<=?
                     AND NOT EXISTS (SELECT 1 FROM homework_attempts t WHERE t.homework=h.id AND t.status='submitted')
                     AND ((? AND s.reminder_channel='sms' AND s.phone IS NOT NULL)
                       OR (? AND s.reminder_channel='telegram' AND s.telegram_chat IS NOT NULL)
                       OR (? AND s.reminder_channel='whatsapp' AND s.whatsapp_phone IS NOT NULL))
                   ORDER BY h.due, h.id LIMIT 1""",
                (now, now + REMINDER_LEAD, bool(send_sms), bool(messengers and messengers.telegram),
                 bool(messengers and messengers.whatsapp)),
            ).fetchone()
            if row is None:
                return sent
            db.execute("UPDATE homework SET reminder='sending',claim_at=? WHERE id=?", (now, row["id"]))
        try:
            if row["reminder_channel"] == "sms":
                send_sms(row["phone"], "Скоро срок сдачи домашнего задания. Подробности в личном кабинете онлайн-доски.")
            else:
                messengers.remind(row)
        except SmsError as error:
            status = "unknown" if error.uncertain else "failed"
            logger.warning("Homework notification %s for %s", status, row["id"])
        else:
            status = "sent"
            sent += 1
        with store.connect() as db:
            db.execute("UPDATE homework SET reminder=? WHERE id=? AND reminder='sending' AND claim_at=?",
                       (status, row["id"], now))
