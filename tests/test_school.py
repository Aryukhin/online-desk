import sqlite3
import tempfile
import threading
import time
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from unittest.mock import patch
from urllib.error import HTTPError

from desk.sms import REMINDER_LEAD, SmsError, send_reminders
from desk.store import SCHEMA, Store, password_record
from tests.test_desk import Client, PASSWORD, identity, put, serve, stroke


class SchoolTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.database = Path(directory.name) / "desk.sqlite3"
        self.messages = []
        self.base = self.enterContext(serve(self.database, PASSWORD, lambda *message: self.messages.append(message)))
        self.teacher = Client(self.base)
        self.teacher.call("/api/login", {"password": PASSWORD})
        self.board = self.teacher.call("/api/boards", {"title": "Урок 1"})["id"]
        self.path = "/api/boards/" + self.board
        self.alice, self.student = self.register("alice")
        self.teacher.call(self.path + "/assignment", {"student": self.alice})

    def assert_http(self, status, action):
        with self.assertRaises(HTTPError) as error:
            action()
        with error.exception as response:
            self.assertEqual(response.code, status, response.read())

    def register(self, username):
        student = self.teacher.call("/api/students", {"name": username.title(), "username": username})["id"]
        token = self.teacher.call("/api/students/" + student + "/enrollment", {})["token"]
        client = Client(self.base, role="student")
        client.call("/api/student/register", {"password": PASSWORD, "token": token})
        return student, client

    def task(self, due, title="Решить упражнение 7"):
        return self.teacher.call(self.path + "/homework", {"student": self.alice, "text": title, "due": due})["id"]

    def bind(self, number="+79991234567"):
        self.student.call("/api/student/phone/start", {"phone": number})
        return self.messages[-1][1].split()[-1]

    def test_account_sees_only_assigned_boards_and_guest_link_still_works(self):
        other, outsider = self.register("boris")
        second = self.teacher.call("/api/boards", {"title": "Урок 2"})["id"]
        self.teacher.call("/api/boards/" + second + "/assignment", {"student": other})
        self.assertEqual([board["id"] for board in self.student.call("/api/student")["boards"]], [self.board])
        self.assertEqual([board["id"] for board in outsider.call("/api/student")["boards"]], [second])
        self.assert_http(403, lambda: outsider.call(self.path + "/sync"))
        self.assert_http(401, lambda: self.teacher.call("/api/student"))
        self.assert_http(401, lambda: self.student.call("/api/boards"))
        self.assert_http(403, lambda: self.student.call(self.path + "/grid", {"grid": "dots"}))
        self.assert_http(403, lambda: self.student.call(self.path + "/presence", {
            "follow": {"id": identity(), "left": 0, "top": 0, "right": 100, "bottom": 100},
        }))
        self.assertEqual(self.student.call(self.path + "/operation", put(stroke()))["status"], "applied")
        self.assertEqual(self.student.call(self.path + "/sync")["participants"], 1)
        teacher_state = self.teacher.call(self.path + "/sync")
        self.assertEqual(teacher_state["participants"], 2)
        guest = Client(self.base, teacher_state["invite"])
        state = guest.call(self.path + "/sync")
        self.assertEqual(state["objects"], teacher_state["objects"])
        self.assertNotIn("student", state)
        self.assertNotIn("invite", state)
        self.teacher.call(self.path + "/assignment", {"student": None})
        self.assertEqual(self.teacher.call(self.path + "/sync")["participants"], 2)
        self.assert_http(403, lambda: self.student.call(self.path + "/sync"))
        self.assertEqual(len(guest.call(self.path + "/sync")["objects"]), 1)

    def test_registration_token_is_one_time_and_reset_revokes_student_sessions(self):
        token = self.teacher.call("/api/students/" + self.alice + "/enrollment", {})["token"]
        new_client = Client(self.base, role="student")
        new_client.call("/api/student/register", {"password": "another-passphrase", "token": token})
        self.assert_http(410, lambda: Client(self.base).call("/api/student/register", {"password": PASSWORD, "token": token}))
        self.assert_http(401, lambda: self.student.call("/api/student"))
        self.assert_http(401, lambda: self.student.call("/api/student/login", {"username": "alice", "password": PASSWORD}))
        new_client.call("/api/student/logout", {})
        new_client.call("/api/student/login", {"username": "alice", "password": "another-passphrase"})
        self.assertEqual(new_client.call("/api/student")["student"]["id"], self.alice)

    def test_notes_are_private_versioned_and_removed_with_the_board(self):
        self.assertEqual(self.teacher.call(self.path + "/notes"), {"text": "", "revision": None})
        payload = {"text": "Повторить дроби", "revision": None}
        saved = self.teacher.call(self.path + "/notes", payload)
        self.assertEqual(self.teacher.call(self.path + "/notes"), saved)
        self.assertEqual(self.teacher.call(self.path + "/notes", payload), saved)
        self.assert_http(409, lambda: self.teacher.call(self.path + "/notes", {**payload, "text": "Перезаписать"}))
        invite = self.teacher.call(self.path + "/sync")["invite"]
        for client in (self.student, Client(self.base, invite)):
            self.assert_http(403, lambda: client.call(self.path + "/notes"))
            self.assert_http(403, lambda: client.call(self.path + "/notes", payload))
            self.assertNotIn("Повторить дроби", repr(client.call(self.path + "/sync")))
        self.teacher.call(self.path + "/delete", {})
        with Store(self.database).connect() as db:
            self.assertEqual(db.execute("SELECT COUNT(*) FROM board_notes").fetchone()[0], 0)

    def test_homework_and_reminders_only_for_current_assignment_and_verified_phone(self):
        now = int(time.time())
        task = identity()
        data = {"id": task, "create": True, "student": self.alice, "text": "Решить упражнение 7", "due": now + 600}
        self.assertEqual(self.teacher.call(self.path + "/homework", data), {"id": task})
        self.assertEqual(self.teacher.call(self.path + "/homework", data), {"id": task})
        self.task(now + REMINDER_LEAD + 600, "Дальнее задание")
        self.assertEqual(self.student.call("/api/student")["homework"][0]["id"], task)
        self.assertEqual(len(self.student.call(self.path + "/homework")["homework"]), 2)
        self.assert_http(403, lambda: self.student.call(self.path + "/homework", {"text": "Изменить"}))
        self.assertEqual(send_reminders(Store(self.database), lambda *args: self.messages.append(args), now), 0)

        code = self.bind()
        wrong = "111111" if code != "111111" else "222222"
        self.assert_http(400, lambda: self.student.call("/api/student/phone/confirm", {"code": wrong}))
        self.assert_http(429, lambda: self.student.call("/api/student/phone/start", {"phone": "+79990000001"}))
        self.student.call("/api/student/phone/confirm", {"code": code})
        self.assertEqual(self.student.call("/api/student")["student"]["phone"], "+79991234567")

        barrier = threading.Barrier(2)
        def run():
            store = Store(self.database)
            barrier.wait(timeout=5)
            return send_reminders(store, lambda *message: self.messages.append(message), now)
        with ThreadPoolExecutor(max_workers=2) as pool:
            jobs = [pool.submit(run) for _ in range(2)]
            self.assertEqual(sorted(job.result() for job in jobs), [0, 1])
        self.assertEqual(len(self.messages), 2)
        self.assertEqual(self.messages[-1][0], "+79991234567")
        self.assertEqual(next(row["reminder"] for row in self.teacher.call(self.path + "/homework")["homework"] if row["id"] == task), "sent")
        self.teacher.call(self.path + "/homework", {
            "id": task, "create": False, "student": self.alice, "text": "Решить упражнение 7 и 8", "due": now + 1200,
        })
        self.assertEqual(next(row["reminder"] for row in self.teacher.call(self.path + "/homework")["homework"] if row["id"] == task), "pending")
        self.student.call("/api/student/phone/remove", {})
        self.assertIsNone(self.student.call("/api/student")["student"]["phone"])
        self.assertEqual(send_reminders(Store(self.database), lambda *args: self.messages.append(args), now + 601), 0)
        self.teacher.call(self.path + "/assignment", {"student": None})
        self.assertEqual(self.student.call("/api/student")["homework"], [])

    def test_expired_code_and_uncertain_provider_response(self):
        clock = int(time.time())
        with patch("desk.school.time.time", return_value=clock):
            code = self.bind()
        with patch("desk.school.time.time", return_value=clock + 601):
            self.assert_http(410, lambda: self.student.call("/api/student/phone/confirm", {"code": code}))
        now = int(time.time())
        assignment = self.task(now + 600)
        store = Store(self.database)
        with store.connect() as db:
            db.execute("UPDATE students SET phone=? WHERE id=?", ("+79991234567", self.alice))
        def gateway(_, __):
            raise SmsError(uncertain=True)
        with self.assertLogs("desk.sms", level="WARNING"):
            self.assertEqual(send_reminders(store, gateway, now), 0)
        entries = self.teacher.call(self.path + "/homework")["homework"]
        self.assertEqual([(entry["id"], entry["reminder"]) for entry in entries], [(assignment, "unknown")])
        self.assertEqual(send_reminders(store, gateway, now + 3), 0)

    def test_version_one_database_migrates_with_existing_material(self):
        old = self.database.parent / "v1.sqlite3"
        board = identity()
        invite = "a" * 43
        with sqlite3.connect(old) as db:
            db.executescript(SCHEMA)
            db.execute("INSERT INTO settings VALUES ('password', ?)", (password_record(PASSWORD),))
            db.execute("INSERT INTO boards VALUES (?,?,?,?)", (board, "Старая доска", invite, 1))
        with serve(old) as address:
            guest = Client(address, invite)
            self.assertEqual(guest.call("/api/boards/" + board + "/sync")["title"], "Старая доска")
            teacher = Client(address)
            teacher.call("/api/login", {"password": PASSWORD})
            self.assertEqual(teacher.call("/api/students"), {"students": []})
        with sqlite3.connect(old) as db:
            self.assertEqual(db.execute("PRAGMA user_version").fetchone()[0], 2)


if __name__ == "__main__":
    unittest.main()
