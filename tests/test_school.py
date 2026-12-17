import json
import sqlite3
import tempfile
import threading
import time
import unittest
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from io import BytesIO
from pathlib import Path
from unittest.mock import patch
from urllib.error import HTTPError
from urllib.parse import parse_qs, quote, urlsplit
from urllib.request import Request

from PIL import Image

from desk.__main__ import backup
from desk.homework_files import ASSIGNMENT_CONTENT_TYPE
from desk.messaging import Messengers, poll_telegram
from desk.schema import DATABASE_VERSION
from desk.sms import REMINDER_LEAD, SmsError, send_reminders
from desk.store import SCHEMA, Store, password_record
from tests.test_desk import Client, PASSWORD, identity, put, serve, stroke


class FakeMessenger:
    def __init__(self):
        self.messages = []
        self.codes = []
        self.incoming = []

    def link(self, token):
        return "https://t.me/desk_example_bot?start=" + token

    def updates(self, offset):
        return [update for update in self.incoming if update["update_id"] >= offset]

    def remind(self, address, text, due, link):
        self.messages.append((address, text, due, link))

    def verify(self, address, code):
        self.codes.append((address, code))


class MessengerConfigTests(unittest.TestCase):
    def test_explicit_http_address_without_domain(self):
        with patch.dict("os.environ", {
            "DESK_PUBLIC_URL": "http://192.0.2.1:8000",
            "DESK_TELEGRAM_BOT_TOKEN": "fixture",
            "DESK_TELEGRAM_BOT_NAME": "test_desk_bot",
            "DESK_WHATSAPP_TOKEN": "fixture",
            "DESK_WHATSAPP_PHONE_ID": "1234",
            "DESK_WHATSAPP_CODE_TEMPLATE": "test_code",
            "DESK_WHATSAPP_REMINDER_TEMPLATE": "test_reminder",
        }, clear=True):
            configured = Messengers.configured()
        self.assertEqual(configured.public_url, "http://192.0.2.1:8000")
        self.assertIsNotNone(configured.telegram)
        self.assertIsNotNone(configured.whatsapp)


class SchoolTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.database = Path(directory.name) / "desk.sqlite3"
        self.messages = []
        self.telegram, self.whatsapp = FakeMessenger(), FakeMessenger()
        self.messengers = Messengers(self.telegram, self.whatsapp, "https://board.example.test")
        self.base = self.enterContext(serve(self.database, PASSWORD, lambda *message: self.messages.append(message),
                                            self.messengers))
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

    def test_teacher_course_is_private_and_keeps_grades_with_plan_edits(self):
        profile = "/api/students/cabinet?section=profile"
        write = "/api/teacher/course"
        data = self.teacher.call(profile)
        self.assertEqual(len(data["course"]["topics"]), 12)
        self.assertEqual(set(data["lessons"]), set(data["topicIds"]))
        self.assertTrue(all(item.get("intuition") and item.get("formulas") and item.get("practice")
                            for item in data["lessons"].values()))
        self.assertEqual(data["course"]["results"], {})
        self.assertNotIn("course", self.student.call("/api/student/cabinet?section=profile"))
        for path in (profile, "/api/teacher/plan.pdf", "/api/teacher/math-ml.ipynb"):
            self.assert_http(401, lambda: self.student.call(path))
        answers = [["7", "3"], ["2", "-1", "Убывает"], ["3", "0,6"], ["8", "10", "64"],
                   ["-2", "2"], ["1"], ["2/5", "0.8"], ["1", "1"], ["8", "4"],
                   ["1/2", "1/2", "ln 2", "Потеря та же"], ["4,8"], ["4"]]
        test = {"revision": 0, "variant": "A", "answers": [
            {"values": values, "unsure": i == 3} for i, values in enumerate(answers)
        ]}
        self.assert_http(401, lambda: self.student.call(write, test))
        self.assert_http(400, lambda: self.teacher.call(write, dict(test, answers=[])))
        course = self.teacher.call(write, test)
        rows = course["results"]["A"]["rows"]
        self.assertEqual([i for i, row in enumerate(rows) if not row["passed"]], [3])
        self.assert_http(409, lambda: self.teacher.call(write, test))
        topics = course["topics"]
        topics[0]["status"] = "done"
        updated = self.teacher.call(write, {"revision": 1, "topics": topics})
        self.assertEqual(updated["topics"][1]["status"], "current")
        self.assertEqual(updated["results"], course["results"])
        self.assertEqual(self.teacher.call(profile)["course"], updated)
        self.assertEqual(self.student.call("/api/student/cabinet?section=plan")["plan"]["topics"], [])

    def test_plan_owned_by_student_and_editable_only_by_teacher(self):
        other, outsider = self.register("boris")
        write = f"/api/students/{self.alice}/plan"
        own = "/api/student/cabinet?section=plan"
        read = "/api/students/cabinet?section=plan&person=" + self.alice
        empty = {"revision": 0, "topics": []}
        self.assertEqual(self.teacher.call(read)["plan"], empty)
        first = dict(id=identity(), title="Дроби", description="Сложение", status="next")
        second = dict(first, id=identity(), title="Степени")
        data = {"revision": 0, "topics": [first, second]}
        saved = self.teacher.call(write, data)
        self.assertEqual(saved["topics"][0]["status"], "current")
        self.assertEqual(self.student.call(own + "&person=" + other)["plan"], saved)
        self.assertEqual(outsider.call(own + "&person=" + self.alice)["plan"], empty)
        self.assert_http(401, lambda: self.student.call(write, data))
        self.assert_http(401, lambda: outsider.call(read))
        self.assert_http(401, lambda: Client(self.base, "x" * 43).call(own))
        self.assert_http(409, lambda: self.teacher.call(write, data))
        saved["topics"][0]["status"] = "done"
        updated = self.teacher.call(write, saved)
        self.assertEqual([item["status"] for item in updated["topics"]], ["done", "current"])
        self.assertEqual(updated, self.teacher.call(read)["plan"])
        self.assertEqual(self.teacher.call(write, dict(updated, topics=[])), dict(empty, revision=3))
        self.assert_http(409, lambda: self.teacher.call(write, updated))

    def test_plan_rejects_invalid_or_duplicate_topics(self):
        write = f"/api/students/{self.alice}/plan"
        item = dict(id=identity(), title="Дроби", description="", status="current")
        for topics in [[item, item], [item, dict(item, id=identity())], [None], [dict(item, title="   ")],
                       [dict(item, description="a" * 1501)], [dict(item, status="invalid")],
                       [dict(item, notes="private")], [item] * 101]:
            self.assert_http(400, lambda: self.teacher.call(write, dict(revision=0, topics=topics)))
        self.assertEqual(self.student.call("/api/student/cabinet?section=plan")["plan"]["revision"], 0)

    def test_plan_migration_from_version_six(self):
        old = self.database.parent / "v6.sqlite3"
        with closing(sqlite3.connect(self.database)) as before, closing(sqlite3.connect(old)) as db:
            before.backup(db)
            db.execute("DROP TABLE homework_files")
            db.execute("DROP TABLE homework_attempts")
            db.execute("ALTER TABLE homework DROP COLUMN revision")
            db.execute("ALTER TABLE students DROP COLUMN archived")
            db.execute("DROP TABLE study_plans")
            db.execute("PRAGMA user_version=6")
        with Store(old).connect() as db:
            self.assertEqual(db.execute("PRAGMA user_version").fetchone()[0], DATABASE_VERSION)
            self.assertEqual(db.execute("SELECT count(*) FROM study_plans").fetchone()[0], 0)
            self.assertEqual(db.execute("SELECT student FROM board_students WHERE board=?", (self.board,)).fetchone()[0],
                             self.alice)

    def test_homework_board_picker_is_private_and_lists_only_assigned_boards(self):
        bob, _ = self.register("bob")
        other_board = self.teacher.call("/api/boards", {"title": "Чужая доска"})["id"]
        self.teacher.call("/api/boards/" + other_board + "/assignment", {"student": bob})
        self.teacher.call(self.path + "/lessons", {"title": "Второй урок", "day": "2026-12-16"})
        endpoint = "/api/students/" + self.alice + "/homework-boards"
        self.assertEqual(self.teacher.call(endpoint)["boards"], [{"id": self.board, "title": "Урок 1"}])
        self.assert_http(401, lambda: self.student.call(endpoint))
        self.teacher.call(self.path + "/assignment", {"student": bob})
        self.assertEqual(self.teacher.call(endpoint)["boards"], [])
        self.assert_http(400, lambda: self.teacher.call(self.path + "/homework", {
            "student": self.alice, "due": int(time.time()) + 3600, "text": "Проверка переназначения",
        }))

    def test_file_only_homework_is_saved_atomically_and_can_be_deleted_from_cabinet(self):
        task, attachment = identity(), identity()
        due = int(time.time()) + 3600
        values = {"id": task, "student": self.alice, "text": " ", "due": due, "create": True}
        pdf = b"%PDF-1.5\n%%EOF\n"
        endpoint = "/api/students/homework/" + task

        def board_upload(content, **fields):
            metadata = json.dumps({**values, "filename": "Материалы.pdf", "attachment": attachment, **fields}).encode()
            headers = {"Content-Type": ASSIGNMENT_CONTENT_TYPE, "X-Desk-Client": self.teacher.actor}
            request = Request(self.base + self.path + "/homework-with-file",
                              len(metadata).to_bytes(4, "big") + metadata + content, headers)
            with self.teacher.http.open(request) as response:
                return json.load(response)

        self.assert_http(400, lambda: self.teacher.call(self.path + "/homework", values))
        self.assert_http(415, lambda: board_upload(b"invalid"))
        self.assertEqual(self.student.call("/api/student/cabinet?section=homework")["items"], [])
        self.assertEqual(board_upload(pdf), {"id": task})
        self.assertEqual(board_upload(pdf), {"id": task})
        rows = self.student.call("/api/student/cabinet?section=homework")["items"]
        self.assertEqual([(row["id"], row["text"], row["material_name"]) for row in rows],
                         [(task, "", "Материалы.pdf")])
        material = endpoint + "/files/" + attachment
        self.assert_http(400, lambda: self.teacher.call(material + "?remove", {}))
        self.assertEqual(self.teacher.call(self.path + "/homework", dict(values, create=False)), {"id": task})
        held = self.teacher.call(endpoint + "/files")
        self.assertEqual(len(held["files"]), 1)
        self.assertEqual(held["files"][0]["mime"], "application/pdf")
        self.assert_http(401, lambda: self.student.call(endpoint + "/delete", {}))
        self.student.call(endpoint.replace("/students/", "/student/") + "/files?submit",
                          {"attempt": identity(), "comment": "Решил"})
        self.assertEqual(self.teacher.call(endpoint + "/delete", {}), {})
        self.assertEqual(self.teacher.call(endpoint + "/delete", {}), {})
        self.assertEqual(self.student.call("/api/student/cabinet?section=homework")["items"], [])
        self.assertEqual(self.teacher.call("/api/students/cabinet?section=homework")["items"], [])
        with Store(self.database).connect() as db:
            self.assertEqual(db.execute("SELECT count(*) FROM homework_files").fetchone()[0], 0)
            self.assertEqual(db.execute("SELECT count(*) FROM homework_attempts").fetchone()[0], 0)

    def test_photo_pdf_is_scoped_to_one_homework_attempt(self):
        task = self.task(int(time.time()) + 3600)
        other_task = self.task(int(time.time()) + 3600, "Другое задание")
        attempt = identity()
        teacher = f"/api/students/homework/{task}/files"
        student = f"/api/student/homework/{task}/files"
        export = "/" + attempt + "?photos-pdf"
        _, outsider = self.register("boris")

        def upload_file(attempt_id, filename, data):
            headers = {"X-Desk-File-Name": quote(filename), "X-Desk-Attempt": attempt_id}
            request = Request(self.base + student + "/" + identity() + "?upload", data, headers)
            with self.student.http.open(request) as reply:
                self.assertEqual(reply.status, 201)

        def upload_photo(attempt_id, filename, format):
            data = BytesIO()
            with Image.new("RGB", (60, 40), "blue") as image:
                image.save(data, format)
            upload_file(attempt_id, filename, data.getvalue())

        def download(client, path):
            with client.http.open(self.base + path) as reply:
                self.assertEqual(reply.headers["Content-Type"], "application/pdf")
                self.assertIn("attachment;", reply.headers["Content-Disposition"])
                self.assertEqual(reply.headers["Cache-Control"], "no-store")
                payload = reply.read()
                self.assertTrue(payload.startswith(b"%PDF-"))
                return payload

        upload_photo(attempt, "Фото.jpg", "JPEG")
        self.assertIn(b"/Count 1", download(self.student, student + export))
        self.assert_http(404, lambda: download(self.teacher, teacher + export))
        self.assert_http(404, lambda: download(outsider, student + export))
        self.assert_http(401, lambda: download(Client(self.base), student + export))
        self.student.call(student + "?submit", {"attempt": attempt})
        self.assertIn(b"/Count 1", download(self.teacher, teacher + export))
        self.assert_http(404, lambda: download(self.teacher, teacher.replace(task, other_task) + export))

        self.teacher.call(teacher + "?review", {
            "attempt": attempt, "status": "returned", "comment": "Ещё раз", "revision": self.teacher.call(teacher)["revision"],
        })
        next_attempt = identity()
        for number in range(1, 6):
            upload_file(next_attempt, f"Документ {number}.pdf", b"%PDF-1.5\n%%EOF\n")
        for number in range(1, 8):
            upload_photo(next_attempt, f"Лист {number}.png", "PNG")
        self.assert_http(409, lambda: upload_file(next_attempt, "Шестой документ.pdf", b"%PDF-1.5\n%%EOF\n"))
        self.student.call(student + "?submit", {"attempt": next_attempt})
        self.assertIn(b"/Count 1", download(self.teacher, teacher + export))
        self.assertIn(b"/Count 7", download(self.teacher, teacher + "/" + next_attempt + "?photos-pdf"))
        self.teacher.call(f"/api/students/homework/{task}/delete", {})
        self.assert_http(404, lambda: download(self.teacher, teacher + export))

    def test_files_are_private_and_submission_history_survives_retry_and_restore(self):
        task = self.task(int(time.time()) + 3600)
        teacher = "/api/students/homework/" + task + "/files"
        student = "/api/student/homework/" + task + "/files"
        pdf = b"%PDF-1.5\n%%EOF\n"
        other, outsider = self.register("boris")
        file_id, answer_id, attempt = identity(), identity(), identity()

        def upload(client, endpoint, name, content, submission=None):
            headers = {"X-Desk-File-Name": quote(name)}
            if submission:
                headers["X-Desk-Attempt"] = submission
            response = client.http.open(Request(self.base + endpoint + "?upload", data=content, headers=headers))
            with response:
                return json.load(response)

        self.assert_http(415, lambda: upload(self.teacher, teacher + "/" + file_id, "worksheet.pdf", b"not PDF"))
        self.assertEqual(upload(self.teacher, teacher + "/" + file_id, "Задачи.pdf", pdf)["size"], len(pdf))
        self.assertEqual(upload(self.teacher, teacher + "/" + file_id, "Задачи.pdf", pdf)["id"], file_id)
        self.assertEqual(len(self.student.call(student)["files"]), 1)
        with self.student.http.open(self.base + student + "/" + file_id) as response:
            self.assertEqual(response.read(), pdf)
            self.assertIn("attachment;", response.headers["Content-Disposition"])
        self.assert_http(404, lambda: outsider.http.open(self.base + student + "/" + file_id))
        self.assert_http(401, lambda: Client(self.base).http.open(self.base + student + "/" + file_id))
        self.assert_http(401, lambda: self.student.http.open(self.base + teacher + "/" + file_id))
        upload(self.student, student + "/" + answer_id, "Решение.pdf", pdf, attempt)
        self.assertEqual(self.teacher.call(teacher)["attempts"], [])
        self.assert_http(404, lambda: self.teacher.http.open(self.base + teacher + "/" + answer_id))
        self.student.call(student + "?submit", {"attempt": attempt})
        self.student.call(student + "?submit", {"attempt": attempt})
        self.assertEqual(self.teacher.call(teacher)["attempts"][0]["status"], "submitted")
        self.assertEqual(self.teacher.call("/api/students/cabinet?section=homework&status=review")["items"][0]["id"], task)
        self.bind()
        self.student.call("/api/student/phone/confirm", {"code": self.messages[-1][1].split()[-1]})
        self.assertEqual(send_reminders(Store(self.database), lambda *args: self.messages.append(args)), 0)
        self.teacher.call(teacher + "?review", {
            "attempt": attempt, "status": "returned", "comment": "Проверьте знак", "revision": self.teacher.call(teacher)["revision"],
        })
        next_attempt = identity()
        self.student.call(student + "?submit", {"attempt": next_attempt, "comment": "Исправлено"})
        self.teacher.call(teacher + "?review", {
            "attempt": next_attempt, "status": "accepted", "revision": self.teacher.call(teacher)["revision"],
        })
        status = self.student.call(student)
        self.assertEqual([a["status"] for a in status["attempts"]], ["returned", "accepted"])
        self.assertTrue(status["completed"])
        copied = self.database.parent / "copy.sqlite3"
        backup(self.database, copied)
        with Store(copied).connect() as db:
            self.assertEqual(db.execute("SELECT data FROM homework_files WHERE id=?", (answer_id,)).fetchone()[0], pdf)
        self.teacher.call(self.path + "/assignment", {"student": other})
        self.assert_http(404, lambda: self.student.call(student))
        self.assert_http(404, lambda: outsider.call(student))
        self.assertEqual(len(self.teacher.call(teacher)["attempts"]), 2)

    def test_archive_revokes_students_and_guest_links_and_keeps_lesson_materials(self):
        task = self.task(int(time.time()) + 3600)
        invite = self.teacher.call(self.path + "/sync")["invite"]
        guest = Client(self.base, invite)
        self.assertEqual(guest.call(self.path + "/sync")["title"], "Урок 1")
        self.teacher.call(f"/api/students/{self.alice}/archive", {})
        self.assertEqual(self.teacher.call("/api/students")["students"], [])
        self.assertEqual(self.teacher.call("/api/students/cabinet?section=students")["items"], [])
        self.assert_http(401, lambda: self.student.call("/api/student"))
        self.assert_http(403, lambda: guest.call(self.path + "/sync"))
        self.assert_http(404, lambda: self.teacher.call(f"/api/students/{self.alice}/enrollment", {}))
        self.assertEqual(self.teacher.call(self.path + "/sync")["title"], "Урок 1")
        self.assertEqual(self.teacher.call(self.path + "/homework")["homework"][0]["id"], task)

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

    def test_cabinet_filters_pagination_and_permissions(self):
        cabinet = "/api/students/cabinet"
        student_cabinet = "/api/student/cabinet"
        self.teacher.call(self.path + "/name", {"title": "Алгебра"})
        self.task(int(time.time()) + 7200)
        self.assert_http(401, lambda: self.student.call(cabinet + "?section=boards"))
        self.assert_http(400, lambda: self.student.call(student_cabinet + "?section=students"))
        for index in range(25):
            self.teacher.call("/api/boards", {"title": f"Board {index:02d}"})
        page = self.teacher.call(cabinet + "?section=boards")
        self.assertEqual(len(page["items"]), 24)
        self.assertTrue(page["more"])
        last = self.teacher.call(cabinet + "?section=boards&page=2")
        self.assertEqual(len(last["items"]), 2)
        self.assertFalse(last["more"])
        filtered = self.teacher.call(cabinet + "?section=boards&q=%D0%90%D0%9B%D0%93%D0%95%D0%91%D0%A0%D0%90")
        self.assertEqual([item["id"] for item in filtered["items"]], [self.board])
        owned = self.student.call(student_cabinet + "?section=boards&person=other")
        self.assertEqual([item["id"] for item in owned["items"]], [self.board])
        summary = self.student.call(student_cabinet)
        self.assertEqual(summary["recent"]["id"], self.board)
        self.assertEqual(summary["homework"][0]["text"], "Решить упражнение 7")
        self.teacher.call(self.path + "/assignment", {"student": None})
        self.assertEqual(self.student.call(student_cabinet + "?section=homework")["items"], [])

    def test_registration_token_is_one_time_and_reset_revokes_student_sessions(self):
        token = self.teacher.call("/api/students/" + self.alice + "/enrollment", {})["token"]
        new_client = Client(self.base, role="student")
        self.assert_http(400, lambda: new_client.call("/api/student/register", {"password": "Passw0r", "token": token}))
        new_client.call("/api/student/register", {"password": "Passw0rd", "token": token})
        self.assert_http(410, lambda: Client(self.base).call("/api/student/register", {"password": PASSWORD, "token": token}))
        self.assert_http(401, lambda: self.student.call("/api/student"))
        self.assert_http(401, lambda: self.student.call("/api/student/login", {"username": "alice", "password": PASSWORD}))
        new_client.call("/api/student/logout", {})
        new_client.call("/api/student/login", {"username": "alice", "password": "Passw0rd"})
        self.assertEqual(new_client.call("/api/student")["student"]["id"], self.alice)

    def test_password_reset_requests_use_teacher_approval(self):
        anonymous = Client(self.base)
        request = "/api/student/password-reset"
        self.assertEqual(anonymous.call(request, {"username": "alice"}), anonymous.call(request, {"username": "unknown"}))
        reset = self.teacher.call("/api/students")["students"][0]["password_reset"]
        anonymous.call(request, {"username": "alice"})
        self.assertEqual(self.teacher.call("/api/students")["students"][0]["password_reset"], reset)
        path = "/api/students/password-resets/" + reset
        self.assert_http(401, lambda: self.student.call(path, {"action": "approve"}))
        self.assertEqual(self.teacher.call(path, {"action": "reject"}), {})
        self.assert_http(404, lambda: self.teacher.call(path, {"action": "approve"}))
        self.assertIsNone(self.teacher.call("/api/students")["students"][0]["password_reset"])

        anonymous.call(request, {"username": "alice"})
        reset = self.teacher.call("/api/students")["students"][0]["password_reset"]
        token = self.teacher.call("/api/students/password-resets/" + reset, {"action": "approve"})["token"]
        self.assertEqual(self.student.call("/api/student")["student"]["id"], self.alice)
        payload = {"token": token, "password": "Newpass8"}
        anonymous.call("/api/student/register", payload)
        self.assert_http(410, lambda: Client(self.base).call("/api/student/register", payload))
        self.assert_http(401, lambda: self.student.call("/api/student"))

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
            db.execute("UPDATE students SET phone=?,reminder_channel='sms' WHERE id=?", ("+79991234567", self.alice))
        def gateway(_, __):
            raise SmsError(uncertain=True)
        with self.assertLogs("desk.sms", level="WARNING"):
            self.assertEqual(send_reminders(store, gateway, now), 0)
        entries = self.teacher.call(self.path + "/homework")["homework"]
        self.assertEqual([(entry["id"], entry["reminder"]) for entry in entries], [(assignment, "unknown")])
        self.assertEqual(send_reminders(store, gateway, now + 3), 0)

    def test_profile_and_two_lessons_keep_assignments_and_objects_separate(self):
        profile = "/api/students/" + self.alice + "/profile"
        fields = {"name": "Алиса", "subject": "Алгебра", "level": "7 класс", "goals": "Дроби", "notes": "Личная запись"}
        self.teacher.call(profile, fields)
        self.assertEqual(self.teacher.call(profile), fields)
        self.assert_http(401, lambda: self.student.call(profile))
        first = self.teacher.call(self.path + "/lessons", {"title": "Дроби", "day": "2026-12-06"})["id"]
        second = self.teacher.call(self.path + "/lessons", {"title": "Уравнения", "day": "2026-12-07"})["id"]
        lesson = "/api/boards/" + first
        self.teacher.call(self.path + "/operation", put(stroke()))
        self.teacher.call(lesson + "/operation", put(stroke("#14795c")))
        token = self.teacher.call(self.path + "/sync")["invite"]
        guest = Client(self.base, token)
        self.assertEqual(self.student.call(lesson + "/sync")["objects"][0]["value"]["color"], "#14795c")
        self.assertEqual(guest.call("/api/boards/" + second + "/sync")["objects"], [])
        self.assertEqual([x["id"] for x in guest.call(self.path + "/lessons")["lessons"]],
                         [second, first, self.board])
        self.assertEqual(len(self.teacher.call("/api/boards")["boards"]), 1)

        due = int(time.time()) + 3600
        task = self.teacher.call(lesson + "/homework", {"student": self.alice, "text": "Решить дроби", "due": due})["id"]
        record = self.student.call("/api/student")["homework"][0]
        self.assertEqual((record["lesson"], record["title"], record["day"]), (first, "Дроби", "2026-12-06"))
        self.assertEqual(self.student.call(self.path + "/homework")["homework"], [])
        self.teacher.call(lesson + "/homework", {"student": self.alice, "id": task, "action": "complete"})
        self.assertTrue(self.student.call(lesson + "/homework")["homework"][0]["completed"])
        self.teacher.call(lesson + "/homework", {"student": self.alice, "id": task, "action": "delete"})
        self.assertEqual(self.student.call(lesson + "/homework")["homework"], [])
        self.teacher.call(self.path + "/invite", {})
        self.assert_http(403, lambda: guest.call(lesson + "/sync"))
        self.teacher.call(self.path + "/delete", {})
        self.assert_http(403, lambda: self.student.call(lesson + "/sync"))

    def test_messenger_enrollment_delivery_and_disable(self):
        due = int(time.time()) + 3600
        self.task(due, "Решить уравнение")
        link = self.student.call("/api/student/notifications", {"channel": "telegram"})["link"]
        token = parse_qs(urlsplit(link).query)["start"][0]
        self.telegram.incoming.append({"update_id": 1, "message": {
            "chat": {"type": "private", "id": 1234}, "text": "/start " + token,
        }})
        store = Store(self.database)
        poll_telegram(store, self.telegram)
        self.assertEqual(self.student.call("/api/student")["student"]["reminder_channel"], "telegram")
        self.assertEqual(send_reminders(store, messengers=self.messengers), 1)
        self.assertEqual(self.telegram.messages[0][0:2], ("1234", "Решить уравнение"))
        self.assertIn(self.board, self.telegram.messages[0][3])
        self.assertEqual(send_reminders(store, messengers=self.messengers), 0)

        self.student.call("/api/student/phone/start", {"phone": "+79990000001", "channel": "whatsapp"})
        self.student.call("/api/student/phone/confirm", {"code": self.whatsapp.codes[0][1]})
        self.assertEqual(self.student.call("/api/student")["student"]["reminder_channel"], "whatsapp")
        self.task(due, "Задание WhatsApp")
        self.assertEqual(send_reminders(store, messengers=self.messengers), 1)
        self.assertEqual(self.whatsapp.messages[0][0:2], ("+79990000001", "Задание WhatsApp"))
        self.student.call("/api/student/notifications", {"channel": "off"})
        self.task(due, "Без напоминания")
        self.assertEqual(send_reminders(store, messengers=self.messengers), 0)

    def test_version_one_database_migrates_with_existing_material(self):
        old = self.database.parent / "v1.sqlite3"
        board = identity()
        invite = "a" * 43
        with closing(sqlite3.connect(old)) as db, db:
            db.executescript(SCHEMA)
            db.execute("INSERT INTO settings VALUES ('password', ?)", (password_record(PASSWORD),))
            db.execute("INSERT INTO boards VALUES (?,?,?,?)", (board, "Старая доска", invite, 1))
            raw = {"type": "image", "x": 1, "y": 2, "w": 30, "h": 40,
                   "src": "data:image/png;base64,iVBORw0KGgo="}
            obj, rev = identity(), identity()
            db.execute("INSERT INTO objects VALUES (?,?,?,?,?,?)", (board, obj, rev, rev, 1, json.dumps(raw)))
            snapshot = {"id": obj, "revision": rev, "source": rev, "position": 1, "value": raw}
            db.execute("INSERT INTO operations (seq,board,id,actor,kind,status,target,after) VALUES (?,?,?,?,?,?,?,?)",
                       (1, board, rev, "teacher:test", "put", "applied", obj, json.dumps(snapshot)))
        with serve(old) as address:
            guest = Client(address, invite)
            path = "/api/boards/" + board
            state = guest.call(path + "/sync")
            self.assertEqual(state["title"], "Старая доска")
            asset = state["objects"][0]["value"]["asset"]
            with guest.http.open(Request(address + path + "/assets/" + asset, headers={
                "Authorization": "Bearer " + invite, "X-Desk-Client": guest.actor,
            })) as response:
                self.assertEqual(response.read(), b"\x89PNG\r\n\x1a\n")
                self.assertEqual(response.headers["Content-Type"], "image/png")
            teacher = Client(address)
            teacher.call("/api/login", {"password": PASSWORD})
            self.assertEqual(teacher.call("/api/students"), {"students": []})
        with closing(sqlite3.connect(old)) as db, db:
            self.assertEqual(db.execute("PRAGMA user_version").fetchone()[0], DATABASE_VERSION)
            self.assertNotIn("base64", db.execute("SELECT after FROM operations").fetchone()[0])
            self.assertEqual(db.execute("SELECT count(*) FROM board_assets").fetchone()[0], 1)

    def test_homework_status_transitions_permissions_history_and_reminders(self):
        now = int(time.time())
        due = now + 7200
        task = self.task(due, "Решить систему уравнений")
        teacher_files = f"/api/students/homework/{task}/files"
        student_files = f"/api/student/homework/{task}/files"
        other, outsider = self.register("boris")
        pdf = b"%PDF-1.5\n%%EOF\n"

        def photo_bytes(color):
            buf = BytesIO()
            with Image.new("RGB", (40, 30), color) as img:
                img.save(buf, "PNG")
            return buf.getvalue()

        def upload(client, endpoint, name, content, submission=None):
            headers = {"X-Desk-File-Name": quote(name)}
            if submission:
                headers["X-Desk-Attempt"] = submission
            with client.http.open(Request(self.base + endpoint + "?upload", data=content, headers=headers)) as reply:
                return json.load(reply)

        # 1. No-submission transitions (assigned <-> accepted) and metadata exposure
        meta = self.teacher.call(teacher_files)
        self.assertEqual(meta["status"], "assigned")
        self.assertEqual(meta["due"], due)
        self.assertEqual(meta["transitions"], ["accepted"])
        student_meta = self.student.call(student_files)
        self.assertEqual(student_meta["status"], "assigned")
        self.assertEqual(student_meta["due"], due)
        self.assertEqual(student_meta["transitions"], [])

        # Student and anonymous cannot change status
        self.assert_http(403, lambda: self.student.call(student_files + "?status", {
            "attempt": None, "expectedStatus": "assigned", "revision": meta["revision"], "status": "accepted",
        }))
        self.assert_http(401, lambda: self.student.call(teacher_files + "?status", {
            "attempt": None, "expectedStatus": "assigned", "revision": meta["revision"], "status": "accepted",
        }))
        self.assert_http(401, lambda: Client(self.base).call(teacher_files + "?status", {
            "attempt": None, "expectedStatus": "assigned", "revision": meta["revision"], "status": "accepted",
        }))
        self.assert_http(403, lambda: self.teacher.http.open(Request(
            self.base + teacher_files + "?status",
            json.dumps({"attempt": None, "expectedStatus": "assigned", "revision": meta["revision"], "status": "accepted"}).encode(),
            {"Content-Type": "application/json", "X-Desk-Role": "student"},
        )))

        # Invalid transitions without submission
        for bad in ("submitted", "returned", "assigned"):
            self.assert_http(400, lambda s=bad: self.teacher.call(teacher_files + "?status", {
                "attempt": None, "expectedStatus": "assigned", "revision": meta["revision"], "status": s, "comment": "Комментарий",
            }))
        self.assert_http(400, lambda: self.teacher.call(teacher_files + "?status", {
            "attempt": None, "expectedStatus": "assigned", "revision": meta["revision"], "status": "accepted", "comment": "Без попытки",
        }))
        self.assert_http(400, lambda: self.teacher.call(teacher_files + "?status", {
            "attempt": None, "expectedStatus": "assigned", "status": "accepted",
        }))

        # Manual completion without submission: assigned -> accepted -> assigned
        accepted = self.teacher.call(teacher_files + "?status", {
            "attempt": None, "expectedStatus": "assigned", "revision": meta["revision"], "status": "accepted",
        })
        self.assertEqual(accepted["status"], "accepted")
        self.assertTrue(accepted["completed"])
        self.assertEqual(accepted["transitions"], ["assigned"])
        self.assertEqual(accepted["revision"], meta["revision"] + 1)
        self.assertEqual([r["id"] for r in self.teacher.call("/api/students/cabinet?section=homework&status=done")["items"]], [task])
        self.assertEqual(self.teacher.call("/api/students/cabinet?section=homework&status=open")["items"], [])
        reopened = self.teacher.call(teacher_files + "?status", {
            "attempt": None, "expectedStatus": "accepted", "revision": accepted["revision"], "status": "assigned",
        })
        self.assertEqual(reopened["status"], "assigned")
        self.assertFalse(reopened["completed"])
        self.assertEqual(reopened["transitions"], ["accepted"])
        self.assertEqual([r["id"] for r in self.teacher.call("/api/students/cabinet?section=homework&status=open")["items"]], [task])
        # Stale form from before assigned -> accepted -> assigned cycle is rejected
        self.assert_http(409, lambda: self.teacher.call(teacher_files + "?status", {
            "attempt": None, "expectedStatus": "assigned", "revision": meta["revision"], "status": "accepted",
        }))

        # 2. Submission transitions, history & draft preservation, preview access checks
        attempt1 = identity()
        photo1_id, doc1_id = identity(), identity()
        photo1 = photo_bytes("red")
        upload(self.student, student_files + "/" + photo1_id, "Лист 1.png", photo1, attempt1)
        upload(self.student, student_files + "/" + doc1_id, "Решение.pdf", pdf, attempt1)
        # Draft photo is hidden from teacher and outsider before submission
        self.assert_http(404, lambda: self.teacher.http.open(self.base + teacher_files + "/" + photo1_id))
        self.assert_http(404, lambda: outsider.http.open(self.base + student_files + "/" + photo1_id))

        self.student.call(student_files + "?submit", {"attempt": attempt1, "comment": "Первая попытка"})
        # After submit, teacher and assigned student can fetch photo for preview/download; outsider/anon cannot
        with self.teacher.http.open(self.base + teacher_files + "/" + photo1_id) as reply:
            self.assertEqual(reply.read(), photo1)
            self.assertEqual(reply.headers["Cache-Control"], "no-store")
        with self.student.http.open(self.base + student_files + "/" + photo1_id) as reply:
            self.assertEqual(reply.read(), photo1)
        self.assert_http(404, lambda: outsider.http.open(self.base + student_files + "/" + photo1_id))
        self.assert_http(401, lambda: Client(self.base).http.open(self.base + student_files + "/" + photo1_id))
        self.assert_http(401, lambda: self.student.http.open(self.base + teacher_files + "/" + photo1_id))

        submitted_meta = self.teacher.call(teacher_files)
        self.assertEqual(submitted_meta["status"], "submitted")
        self.assertEqual(submitted_meta["transitions"], ["returned", "accepted"])
        self.assertEqual([r["id"] for r in self.teacher.call("/api/students/cabinet?section=homework&status=review")["items"]], [task])

        # Returning requires feedback and rejects past due dates
        self.assert_http(400, lambda: self.teacher.call(teacher_files + "?status", {
            "attempt": attempt1, "expectedStatus": "submitted", "revision": submitted_meta["revision"], "status": "returned", "comment": "   ",
        }))
        self.assert_http(400, lambda: self.teacher.call(teacher_files + "?status", {
            "attempt": attempt1, "expectedStatus": "submitted", "revision": submitted_meta["revision"], "status": "returned",
            "comment": "Исправьте", "due": now - 60,
        }))

        # submitted -> returned without due preserves existing due
        ret = self.teacher.call(teacher_files + "?status", {
            "attempt": attempt1, "expectedStatus": "submitted", "revision": submitted_meta["revision"], "status": "returned", "comment": "Проверьте знак",
        })
        self.assertEqual(ret["status"], "returned")
        self.assertEqual(ret["due"], due)
        self.assertEqual(ret["transitions"], ["submitted", "accepted"])
        self.assertEqual(self.teacher.call("/api/students/cabinet?section=homework&status=review")["items"], [])
        self.assertEqual([r["id"] for r in self.teacher.call("/api/students/cabinet?section=homework&status=open")["items"]], [task])

        # Student starts draft for attempt 2 while returned; must survive teacher status changes
        draft2, draft_file = identity(), identity()
        upload(self.student, student_files + "/" + draft_file, "Черновик.pdf", pdf, draft2)

        # returned -> submitted appends feedback without overwriting prior review
        back_to_review = self.teacher.call(teacher_files + "?status", {
            "attempt": attempt1, "expectedStatus": "returned", "revision": ret["revision"], "status": "submitted", "comment": "Перепроверю",
        })
        self.assertEqual(back_to_review["status"], "submitted")
        self.assertEqual(back_to_review["attempts"][0]["review"], "Проверьте знак\n\nПерепроверю")
        self.assertEqual([r["id"] for r in self.teacher.call("/api/students/cabinet?section=homework&status=review")["items"]], [task])
        self.assertEqual({a["id"]: a["status"] for a in self.student.call(student_files)["attempts"]},
                         {attempt1: "submitted", draft2: "draft"})

        # submitted -> accepted appends review and synchronizes filters
        done = self.teacher.call(teacher_files + "?status", {
            "attempt": attempt1, "expectedStatus": "submitted", "revision": back_to_review["revision"], "status": "accepted", "comment": "Верно",
        })
        self.assertEqual(done["status"], "accepted")
        self.assertTrue(done["completed"])
        self.assertEqual(done["transitions"], ["submitted", "returned"])
        self.assertEqual(done["attempts"][0]["review"], "Проверьте знак\n\nПерепроверю\n\nВерно")
        self.assertEqual([r["id"] for r in self.teacher.call("/api/students/cabinet?section=homework&status=done")["items"]], [task])
        self.assertEqual(self.teacher.call("/api/students/cabinet?section=homework&status=open")["items"], [])

        # Invalid & stale writes rejected
        self.assert_http(400, lambda: self.teacher.call(teacher_files + "?status", {
            "attempt": attempt1, "expectedStatus": "accepted", "revision": done["revision"], "status": "assigned",
        }))
        self.assert_http(409, lambda: self.teacher.call(teacher_files + "?status", {
            "attempt": attempt1, "expectedStatus": "submitted", "revision": back_to_review["revision"], "status": "returned", "comment": "Устарело",
        }))
        self.assert_http(409, lambda: self.teacher.call(teacher_files + "?status", {
            "attempt": None, "expectedStatus": "accepted", "revision": done["revision"], "status": "submitted",
        }))

        # Reopen accepted -> submitted preserves files, comments, reviews, and student draft
        reopen_review = self.teacher.call(teacher_files + "?status", {
            "attempt": attempt1, "expectedStatus": "accepted", "revision": done["revision"], "status": "submitted",
        })
        self.assertEqual(reopen_review["status"], "submitted")
        self.assertFalse(reopen_review["completed"])
        self.assertEqual(reopen_review["attempts"][0]["comment"], "Первая попытка")
        self.assertEqual(reopen_review["attempts"][0]["review"], "Проверьте знак\n\nПерепроверю\n\nВерно")
        self.assertEqual([f["id"] for f in reopen_review["attempts"][0]["files"]], [photo1_id, doc1_id])
        self.assertEqual([r["id"] for r in self.teacher.call("/api/students/cabinet?section=homework&status=review")["items"]], [task])
        self.assertEqual(self.teacher.call("/api/students/cabinet?section=homework&status=done")["items"], [])

        # Stale form from before submitted -> accepted -> submitted cycle is rejected even though status & attempt match
        stale_due = now + 9000
        self.assert_http(409, lambda: self.teacher.call(teacher_files + "?status", {
            "attempt": attempt1, "expectedStatus": "submitted", "revision": back_to_review["revision"],
            "status": "returned", "comment": "Из устаревшей вкладки", "due": stale_due,
        }))
        after_stale = self.teacher.call(teacher_files)
        self.assertEqual(after_stale["status"], "submitted")
        self.assertEqual(after_stale["due"], due)
        self.assertEqual(after_stale["revision"], reopen_review["revision"])
        self.assertEqual(after_stale["attempts"][0]["review"], "Проверьте знак\n\nПерепроверю\n\nВерно")

        # Accept again, then reopen accepted -> returned WITH new future due resets reminder & triggers SMS
        reaccepted = self.teacher.call(teacher_files + "?status", {
            "attempt": attempt1, "expectedStatus": "submitted", "revision": reopen_review["revision"], "status": "accepted",
        })
        store = Store(self.database)
        with store.connect() as db:
            db.execute("UPDATE students SET phone=?,reminder_channel='sms' WHERE id=?", ("+79991234567", self.alice))
            db.execute("UPDATE homework SET reminder='sent',claim_at=? WHERE id=?", (now - 100, task))

        # Reopening accepted -> returned without due preserves reminder='sent' and due
        ret_keep_due = self.teacher.call(teacher_files + "?status", {
            "attempt": attempt1, "expectedStatus": "accepted", "revision": reaccepted["revision"], "status": "returned", "comment": "Уточните ответ",
        })
        self.assertEqual(ret_keep_due["due"], due)
        with store.connect() as db:
            rem_row = db.execute("SELECT due,reminder,claim_at FROM homework WHERE id=?", (task,)).fetchone()
            self.assertEqual((rem_row["due"], rem_row["reminder"]), (due, "sent"))
            self.assertIsNotNone(rem_row["claim_at"])
        self.assertEqual(send_reminders(store, lambda *args: self.messages.append(args), now), 0)

        # returned -> accepted directly (with no comment preserves reviews)
        direct_accepted = self.teacher.call(teacher_files + "?status", {
            "attempt": attempt1, "expectedStatus": "returned", "revision": ret_keep_due["revision"], "status": "accepted",
        })
        # accepted -> returned WITH new future due resets reminder='pending' and claim_at=NULL
        new_due = now + 3600
        ret_new_due = self.teacher.call(teacher_files + "?status", {
            "attempt": attempt1, "expectedStatus": "accepted", "revision": direct_accepted["revision"], "status": "returned",
            "comment": "Доработайте до нового срока", "due": new_due,
        })
        self.assertEqual(ret_new_due["status"], "returned")
        self.assertEqual(ret_new_due["due"], new_due)
        with store.connect() as db:
            rem_row = db.execute("SELECT due,reminder,claim_at FROM homework WHERE id=?", (task,)).fetchone()
            self.assertEqual((rem_row["due"], rem_row["reminder"], rem_row["claim_at"]), (new_due, "pending", None))
        self.assertEqual(send_reminders(store, lambda *args: self.messages.append(args), now), 1)

        # Student submits preserved draft2; older attempt1 stays immutable and cannot be mutated via ?status
        self.student.call(student_files + "?submit", {"attempt": draft2, "comment": "Вторая попытка"})
        draft2_meta = self.teacher.call(teacher_files)
        self.assert_http(409, lambda: self.teacher.call(teacher_files + "?status", {
            "attempt": attempt1, "expectedStatus": "submitted", "revision": draft2_meta["revision"], "status": "accepted",
        }))
        # While submitted, reminders do not fire even if reminder='pending'
        with store.connect() as db:
            db.execute("UPDATE homework SET reminder='pending',claim_at=NULL WHERE id=?", (task,))
        self.assertEqual(send_reminders(store, lambda *args: self.messages.append(args), now), 0)

        # Overdue stays independent from review status
        with store.connect() as db:
            db.execute("UPDATE homework SET due=? WHERE id=?", (now - 3600, task))
        overdue_items = self.teacher.call("/api/students/cabinet?section=homework&status=overdue")["items"]
        review_items = self.teacher.call("/api/students/cabinet?section=homework&status=review")["items"]
        self.assertEqual([(r["id"], r["status"]) for r in overdue_items], [(task, "submitted")])
        self.assertEqual([(r["id"], r["status"]) for r in review_items], [(task, "submitted")])

        # Accept attempt2, then verify board reopen/complete actions stay synchronized with submission_status
        accepted2 = self.teacher.call(teacher_files + "?status", {
            "attempt": draft2, "expectedStatus": "submitted", "revision": draft2_meta["revision"], "status": "accepted",
        })
        self.assertEqual(self.teacher.call("/api/students/cabinet?section=homework&status=overdue")["items"], [])
        self.teacher.call(self.path + "/homework", {"student": self.alice, "id": task, "action": "reopen"})
        after_board_reopen = self.teacher.call(teacher_files)
        self.assertEqual(after_board_reopen["status"], "submitted")
        self.assertEqual(after_board_reopen["revision"], accepted2["revision"] + 1)
        self.assertEqual([a["status"] for a in after_board_reopen["attempts"]], ["returned", "submitted"])
        self.assertEqual([r["id"] for r in self.teacher.call("/api/students/cabinet?section=homework&status=review")["items"]], [task])
        self.assertEqual([r["id"] for r in self.teacher.call("/api/students/cabinet?section=homework&status=overdue")["items"]], [task])
        # Board complete rejects submitted, accepts returned
        self.assert_http(409, lambda: self.teacher.call(self.path + "/homework", {
            "student": self.alice, "id": task, "action": "complete",
        }))
        returned2 = self.teacher.call(teacher_files + "?status", {
            "attempt": draft2, "expectedStatus": "submitted", "revision": after_board_reopen["revision"], "status": "returned", "comment": "Ещё шаг",
        })
        self.teacher.call(self.path + "/homework", {"student": self.alice, "id": task, "action": "complete"})
        after_board_complete = self.teacher.call(teacher_files)
        self.assertEqual(after_board_complete["status"], "accepted")
        self.assertEqual(after_board_complete["revision"], returned2["revision"] + 1)
        self.assertEqual([a["status"] for a in after_board_complete["attempts"]], ["returned", "accepted"])

        # Reassigned board makes homework non-editable and rejects status writes with 409
        self.teacher.call(self.path + "/assignment", {"student": other})
        reassigned_meta = self.teacher.call(teacher_files)
        self.assertFalse(reassigned_meta["editable"])
        self.assertEqual(reassigned_meta["transitions"], [])
        self.assert_http(409, lambda: self.teacher.call(teacher_files + "?status", {
            "attempt": draft2, "expectedStatus": "accepted", "revision": reassigned_meta["revision"], "status": "submitted",
        }))

    def test_homework_review_retry_checks_deadline_conflict(self):
        now = int(time.time())
        due0 = now + 7200
        due1 = now + 10800
        due2 = now + 14400
        task = self.task(due0, "Проверить повторную отправку проверки")
        teacher_files = f"/api/students/homework/{task}/files"
        student_files = f"/api/student/homework/{task}/files"

        # Case 1: first review sets due1; exact retry succeeds, conflicting due2 or omitted due returns 409
        attempt1 = identity()
        self.student.call(student_files + "?submit", {"attempt": attempt1, "comment": "Попытка 1"})
        rev1 = self.teacher.call(teacher_files)["revision"]
        self.assert_http(400, lambda: self.teacher.call(teacher_files + "?review", {
            "attempt": attempt1, "status": "returned", "comment": "Без ревизии",
        }))
        first = self.teacher.call(teacher_files + "?review", {
            "attempt": attempt1, "status": "returned", "comment": "Перепроверьте шаг 2", "due": due1, "revision": rev1,
        })
        self.assertEqual((first["status"], first["due"]), ("returned", due1))
        retry_same = self.teacher.call(teacher_files + "?review", {
            "attempt": attempt1, "status": "returned", "comment": "Перепроверьте шаг 2", "due": due1, "revision": rev1,
        })
        self.assertEqual((retry_same["status"], retry_same["due"], retry_same["revision"]),
                         ("returned", due1, first["revision"]))
        self.assert_http(409, lambda: self.teacher.call(teacher_files + "?review", {
            "attempt": attempt1, "status": "returned", "comment": "Перепроверьте шаг 2", "due": due2, "revision": rev1,
        }))
        self.assert_http(409, lambda: self.teacher.call(teacher_files + "?review", {
            "attempt": attempt1, "status": "returned", "comment": "Перепроверьте шаг 2", "revision": rev1,
        }))
        self.assertEqual(self.teacher.call(teacher_files)["due"], due1)

        # Case 2: first review omits due; exact retry without due succeeds, retry with new due2 returns 409
        attempt2 = identity()
        self.student.call(student_files + "?submit", {"attempt": attempt2, "comment": "Попытка 2"})
        rev2 = self.teacher.call(teacher_files)["revision"]
        second = self.teacher.call(teacher_files + "?review", {
            "attempt": attempt2, "status": "returned", "comment": "Уточните вывод", "revision": rev2,
        })
        self.assertEqual((second["status"], second["due"]), ("returned", due1))
        retry_no_due = self.teacher.call(teacher_files + "?review", {
            "attempt": attempt2, "status": "returned", "comment": "Уточните вывод", "revision": rev2,
        })
        self.assertEqual((retry_no_due["status"], retry_no_due["due"], retry_no_due["revision"]),
                         ("returned", due1, second["revision"]))
        self.assert_http(409, lambda: self.teacher.call(teacher_files + "?review", {
            "attempt": attempt2, "status": "returned", "comment": "Уточните вывод", "due": due2, "revision": rev2,
        }))
        self.assertEqual(self.teacher.call(teacher_files)["due"], due1)

        # Case 3: stale legacy review after submitted -> accepted -> submitted cycle is rejected with 409
        attempt3 = identity()
        self.student.call(student_files + "?submit", {"attempt": attempt3, "comment": "Попытка 3"})
        rev3 = self.teacher.call(teacher_files)["revision"]
        accepted = self.teacher.call(teacher_files + "?status", {
            "attempt": attempt3, "expectedStatus": "submitted", "revision": rev3, "status": "accepted",
        })
        reopened = self.teacher.call(teacher_files + "?status", {
            "attempt": attempt3, "expectedStatus": "accepted", "revision": accepted["revision"], "status": "submitted",
        })
        self.assert_http(409, lambda: self.teacher.call(teacher_files + "?review", {
            "attempt": attempt3, "status": "accepted", "revision": rev3,
        }))
        after_stale_review = self.teacher.call(teacher_files)
        self.assertEqual((after_stale_review["status"], after_stale_review["revision"]), ("submitted", reopened["revision"]))


if __name__ == "__main__":
    unittest.main()
