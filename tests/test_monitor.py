from contextlib import closing
import json
from pathlib import Path
import sqlite3
import tempfile
import unittest
from unittest.mock import patch

from deploy.monitor import monitor


class MonitorTests(unittest.TestCase):
    def test_alert_requires_consecutive_failures_and_recovery(self):
        state = monitor.advance_alert((False, 0), True, 2)
        self.assertEqual(state, (False, 1))
        state = monitor.advance_alert(state, False, 2)
        self.assertEqual(state, (False, -1))
        for failed in (True, True, True, False):
            state = monitor.advance_alert(state, failed, 2)
        self.assertEqual(state, (True, -1))
        self.assertEqual(monitor.advance_alert(state, False, 2), (False, -2))

    def test_failed_notification_is_retried_without_duplicate_events(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "samples.sqlite3"
            config = {"token": "fake", "chat_id": 1}
            with patch.object(monitor, "telegram_settings", return_value=config), \
                    patch.object(monitor, "probe", return_value={"ok": False, "ms": 1}), \
                    patch.object(monitor, "telegram_api", side_effect=[OSError(), None]) as notify, \
                    patch("builtins.print"):
                for _ in range(4):
                    monitor.collect(path, "external", "https://example.com/health")
            with closing(sqlite3.connect(path)) as db:
                self.assertEqual(db.execute("SELECT COUNT(*) FROM outbox").fetchone(), (0,))
                latest = json.loads(db.execute("SELECT data FROM samples").fetchone()[0])
                self.assertFalse(latest["ok"])
            self.assertEqual(notify.call_count, 2)

    def test_no_remote_plaintext_http(self):
        with self.assertRaises(ValueError):
            monitor.probe("http://example.com/health")
