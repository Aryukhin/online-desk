import io
import json
from pathlib import Path
import tempfile
import time
import unittest
from unittest.mock import Mock

from deploy.monitor import bot, feed

HOST = dict(ram_mib=280, ram_total_mib=457, swap_mib=0, swap_total_mib=1024,
            disk_pct=33, disk_free_mib=6400, cpu_pct=2.1, local_ok=True, time=1000)
SITE = dict(ok=True, http=200, ms=100, tls_days=80)


class BotTests(unittest.TestCase):
    def test_receive_only_expected_telemetry(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "status.json"
            host = dict(HOST, time=int(time.time()))
            feed.receive(io.BytesIO(json.dumps(host).encode()), path)
            for change in [dict(token="ignored"), dict(cpu_pct=float("nan")), dict(disk_pct=101),
                           dict(ram_total_mib=12), dict(time=0), dict(local_ok=1)]:
                with self.assertRaises(ValueError):
                    feed.receive(io.BytesIO(json.dumps(dict(host, **change)).encode()), path)
            self.assertEqual(json.loads(path.read_text()), host)

    def test_levels(self):
        for field, warn, crit, key in [("ram_mib", 85, 59, "RAM"), ("disk_pct", 75, 90, "Диск"),
                                       ("cpu_pct", 85, 95, "CPU"), ("swap_mib", 720, 999, "Swap")]:
            for level, value in enumerate([HOST[field], warn, crit]):
                self.assertEqual(bot.resource_levels(dict(HOST, **{field: value}))[key], level)
        self.assertEqual(bot.resource_levels(dict(HOST, ram_total_mib=3812))["RAM"], 2)
        self.assertEqual(bot.resource_levels(dict(HOST, swap_total_mib=0))["Swap"], 0)

    def test_escalation_recovery_duplicates_and_gaps(self):
        state = {}
        def observe(minute, level):
            bot.observe(state, "RAM", level, "test", 1000 + minute * 60)
        for minute in [0, 1, 3, 3, 4, 5, 6]:
            observe(minute, 1)
        self.assertFalse(state.get("pending"))
        observe(7, 1)
        self.assertIn("Предупреждение", state["pending"][0])
        for minute in range(8, 13):
            observe(minute, 2)
        self.assertIn("Критично", state["pending"][1])
        observe(13, 0)
        self.assertEqual(len(state["pending"]), 2)
        observe(14, 0)
        self.assertIn("Восстановлено", state["pending"][2])

    def test_missing_feed_and_site_errors(self):
        state = {}
        for now in [1120, 1180]:
            bot.check(state, now, HOST, dict(HOST, time=now), dict(ok=False, ms=500))
        self.assertEqual(len(state["pending"]), 2)
        self.assertIn("Нет свежих", bot.answer("server", state, 1180))
        for now in [1240, 1300]:
            host = dict(HOST, time=now)
            bot.check(state, now, host, host, SITE)
        self.assertEqual(len(state["pending"]), 4)
        self.assertIn("нет", bot.answer("alerts", state, 1300))
        for command in bot.COMMANDS:
            self.assertIn("<b>", bot.answer(command, state, 1300))

    def test_retry_persists_and_only_private_owner_can_query(self):
        state = {"pending": ["alert"]}
        bot.check(state, 1000, HOST, HOST, SITE)
        def update(num, chat=123, sender=123, kind="private"):
            return {"update_id": num, "message": {"text": "/site", "date": time.time(),
                    "from": {"id": sender}, "chat": {"type": kind, "id": chat}}}
        updates = [update(1, chat=42), update(2, sender=42), update(3, kind="group"), update(4)]
        api = Mock(side_effect=[OSError(), {}, updates, {}])
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "state.json"
            with self.assertRaises(OSError):
                bot.process(api, 123, state, path, 10)
            self.assertEqual(state["pending"], ["alert"])
            bot.process(api, 123, state, path, 10)
            saved = json.loads(path.read_text())
            self.assertEqual(saved["offset"], 5)
            self.assertFalse(saved["pending"])
            self.assertEqual(api.call_count, 4)
            self.assertIn("HTTPS", api.call_args.args[1]["text"])

    def test_critical_can_ease_before_recovery(self):
        state = {}
        for tick, level in enumerate([2, 2, 1, 1, 0, 0]):
            bot.observe(state, "Диск", level, "test", 1000 + 60 * tick)
        self.assertEqual(len(state["pending"]), 3)
        for message, expected in zip(state["pending"], ["Критично", "Предупреждение", "Восстановлено"]):
            self.assertIn(expected, message)

    def test_bot_checks_after_collection(self):
        for second in range(60):
            delay = bot.next_check(second) - second
            self.assertTrue(45 <= delay < 105)
            self.assertEqual(bot.next_check(second) % 60, 20)
        self.assertEqual(bot.next_check(20), 80)
