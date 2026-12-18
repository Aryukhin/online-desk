import json
import shutil
import sqlite3
import tempfile
import threading
import time
import unittest
from collections import namedtuple
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from io import BytesIO
from pathlib import Path
from unittest.mock import patch
from urllib.error import HTTPError
from urllib.parse import parse_qs, quote, urlsplit
from urllib.request import Request
from zipfile import ZIP_DEFLATED, ZipFile

from PIL import Image

from desk.__main__ import backup
from desk import homework_files as homework_files_module
from desk import self_study as self_study_module
from desk.homework_files import ASSIGNMENT_CONTENT_TYPE, MAX_FILE
from desk.messaging import Messengers, poll_telegram
from desk.schema import DATABASE_VERSION, MIGRATIONS, SCHOOL_SCHEMA
from desk.self_study import SELF_STUDY_FILE_CONTENT_TYPE
from desk.sms import REMINDER_LEAD, SmsError, send_reminders
from desk.store import SCHEMA, Store, password_record
from tests.test_desk import Client, PASSWORD, identity, put, serve, stroke


def synthetic_pdf(title="test"):
    buffer = BytesIO()
    with Image.new("RGB", (8, 8), "white") as image:
        image.save(buffer, format="PDF", title=title)
    return buffer.getvalue()


def synthetic_docx(text="Homework", *, missing_part=None, bad_content_types=False, encrypted=False, zip_bomb=False):
    buffer = BytesIO()
    content_type = (
        "application/octet-stream"
        if bad_content_types
        else "application/vnd.openxmlformats-officedocument.wordprocessingml.document.main+xml"
    )
    parts = {
        "[Content_Types].xml": (
            '<?xml version="1.0" encoding="UTF-8"?>'
            '<Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types">'
            f'<Override PartName="/word/document.xml" ContentType="{content_type}"/>'
            "</Types>"
        ).encode(),
        "_rels/.rels": (
            '<?xml version="1.0" encoding="UTF-8"?>'
            '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships"/>'
        ).encode(),
        "word/document.xml": (
            '<?xml version="1.0" encoding="UTF-8"?>'
            f'<w:document xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main">'
            f"<w:body><w:p><w:r><w:t>{text}</w:t></w:r></w:p></w:body></w:document>"
        ).encode(),
    }
    if missing_part:
        parts.pop(missing_part, None)
    with ZipFile(buffer, "w", compression=ZIP_DEFLATED) as archive:
        for name, content in parts.items():
            archive.writestr(name, content)
        if zip_bomb:
            archive.writestr("word/bomb.xml", b"\x00" * (52 * 1024 * 1024))
    raw = bytearray(buffer.getvalue())
    if encrypted:
        local = raw.find(b"PK\x03\x04")
        central = raw.find(b"PK\x01\x02")
        assert local != -1 and central != -1
        raw[local + 6] |= 1
        raw[central + 8] |= 1
    return bytes(raw)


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
            db.execute("DROP TABLE schedule_lessons")
            db.execute("DROP TABLE schedule_entries")
            db.execute("DROP TABLE guest_links")
            db.execute("DROP INDEX boards_invite")
            db.execute("DROP TABLE self_study_materials")
            db.execute("DROP TABLE self_study_topics")
            db.execute("DROP TABLE self_study_tracks")
            db.execute("DROP TABLE homework_files")
            db.execute("DROP TABLE homework_attempts")
            db.execute("ALTER TABLE homework DROP COLUMN revision")
            db.execute("ALTER TABLE students DROP COLUMN archived")
            db.execute("DROP TABLE study_plans")
            db.execute("PRAGMA user_version=6")
        with Store(old).connect() as db:
            self.assertEqual(db.execute("PRAGMA user_version").fetchone()[0], DATABASE_VERSION)
            self.assertEqual(db.execute("SELECT count(*) FROM study_plans").fetchone()[0], 0)
            self.assertEqual(db.execute("SELECT count(*) FROM self_study_tracks").fetchone()[0], 0)
            self.assertEqual(db.execute("SELECT count(*) FROM self_study_topics").fetchone()[0], 0)
            self.assertEqual(db.execute("SELECT count(*) FROM self_study_materials").fetchone()[0], 0)
            self.assertEqual(db.execute("SELECT count(*) FROM guest_links").fetchone()[0], 0)
            self.assertEqual(db.execute("SELECT student FROM board_students WHERE board=?", (self.board,)).fetchone()[0],
                             self.alice)

    def test_migration_from_version_five(self):
        old = self.database.parent / "v5.sqlite3"
        board = identity()
        lesson = identity()
        student = identity()
        obj = identity()
        rev = identity()
        task = identity()
        invite = "v" * 43
        lesson_invite = "l" * 43
        stroke_value = stroke("#14795c")
        with closing(sqlite3.connect(old)) as db:
            db.execute("PRAGMA foreign_keys=ON")
            for script in (SCHEMA, SCHOOL_SCHEMA, MIGRATIONS[3], MIGRATIONS[4], MIGRATIONS[5]):
                db.executescript(script)
            with db:
                db.execute("PRAGMA foreign_keys=ON")
                db.execute("INSERT INTO settings (key, value) VALUES ('password', ?)", (password_record(PASSWORD),))
                db.execute(
                    "INSERT INTO boards (id, title, invite, updated) VALUES (?, ?, ?, ?)",
                    (board, "Доска v5", invite, 100),
                )
                db.execute(
                    "INSERT INTO boards (id, title, invite, updated) VALUES (?, ?, ?, ?)",
                    (lesson, "Занятие v5", lesson_invite, 101),
                )
                db.execute(
                    "INSERT INTO objects (board, id, revision, source, position, value) VALUES (?, ?, ?, ?, ?, ?)",
                    (board, obj, rev, rev, 1, json.dumps(stroke_value)),
                )
                db.execute(
                    "INSERT INTO students (id, name, username, password, phone, reminder_channel, telegram_chat) "
                    "VALUES (?, ?, ?, ?, ?, ?, ?)",
                    (student, "Мария", "maria", password_record(PASSWORD), "+79990000005", "telegram", "555123"),
                )
                db.execute("INSERT INTO board_students (board, student) VALUES (?, ?)", (board, student))
                db.execute("INSERT INTO board_notes (board, text, revision) VALUES (?, ?, ?)", (board, "Заметка v5", rev))
                db.execute(
                    "INSERT INTO lessons (id, board, day, created) VALUES (?, ?, ?, ?)",
                    (lesson, board, "2026-12-01", 101),
                )
                db.execute(
                    "INSERT INTO student_profiles (student, subject, level, goals, notes) VALUES (?, ?, ?, ?, ?)",
                    (student, "Алгебра", "8 класс", "Повторение", "Личная заметка v5"),
                )
                db.execute(
                    "INSERT INTO homework (id, board, student, text, due, reminder, claim_at, lesson, completed) "
                    "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
                    (task, board, student, "Задача v5", 1800000000, "pending", None, lesson, 0),
                )
                db.execute("PRAGMA user_version=5")
            self.assertEqual(db.execute("PRAGMA user_version").fetchone()[0], 5)

        store = Store(old)
        with store.connect() as db:
            self.assertEqual(db.execute("PRAGMA user_version").fetchone()[0], DATABASE_VERSION)
            self.assertEqual([tuple(row) for row in db.execute("PRAGMA integrity_check").fetchall()], [("ok",)])
            self.assertIsNotNone(store.login(db, PASSWORD))
            tables = {
                row[0] for row in db.execute(
                    "SELECT name FROM sqlite_master WHERE type='table'"
                )
            }
            for expected_table in (
                "password_reset_requests",
                "study_plans",
                "homework_attempts",
                "homework_files",
                "self_study_tracks",
                "self_study_topics",
                "self_study_materials",
                "schedule_entries",
                "schedule_lessons",
            ):
                self.assertIn(expected_table, tables)
            self.assertEqual(db.execute("SELECT count(*) FROM password_reset_requests").fetchone()[0], 0)
            self.assertEqual(db.execute("SELECT count(*) FROM self_study_tracks").fetchone()[0], 0)
            board_row = db.execute("SELECT title, invite FROM boards WHERE id=?", (board,)).fetchone()
            self.assertEqual((board_row["title"], board_row["invite"]), ("Доска v5", invite))
            self.assertEqual(
                json.loads(db.execute("SELECT value FROM objects WHERE board=? AND id=?", (board, obj)).fetchone()[0]),
                stroke_value,
            )
            student_row = db.execute(
                "SELECT name, username, phone, reminder_channel, telegram_chat, archived FROM students WHERE id=?",
                (student,),
            ).fetchone()
            self.assertEqual(tuple(student_row), ("Мария", "maria", "+79990000005", "telegram", "555123", 0))
            self.assertEqual(db.execute("SELECT student FROM board_students WHERE board=?", (board,)).fetchone()[0], student)
            self.assertEqual(db.execute("SELECT text FROM board_notes WHERE board=?", (board,)).fetchone()[0], "Заметка v5")
            self.assertEqual(
                tuple(db.execute("SELECT subject, level, goals, notes FROM student_profiles WHERE student=?", (student,)).fetchone()),
                ("Алгебра", "8 класс", "Повторение", "Личная заметка v5"),
            )
            hw_row = db.execute(
                "SELECT text, lesson, completed, revision FROM homework WHERE id=?",
                (task,),
            ).fetchone()
            self.assertEqual(tuple(hw_row), ("Задача v5", lesson, 0, 0))

    def test_newer_schema_rejected(self):
        self.teacher.call(self.path + "/operation", put(stroke()))
        future = self.database.parent / "future.sqlite3"
        future_version = DATABASE_VERSION + 1
        backup(self.database, future)
        with closing(sqlite3.connect(future)) as db:
            db.execute(f"PRAGMA user_version={future_version}")
            db.commit()

        def snapshot_db(path):
            with closing(sqlite3.connect(path)) as db:
                integrity = db.execute("PRAGMA integrity_check").fetchall()
                version = db.execute("PRAGMA user_version").fetchone()[0]
                schema = db.execute(
                    "SELECT type, name, tbl_name, sql FROM sqlite_master ORDER BY type, name"
                ).fetchall()
                tables = [
                    row[0] for row in db.execute(
                        "SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%' ORDER BY name"
                    )
                ]
                rows = {
                    table: db.execute(f'SELECT * FROM "{table}" ORDER BY rowid').fetchall()
                    for table in tables
                }
                return integrity, version, schema, rows

        before_integrity, before_version, before_schema, before_rows = snapshot_db(future)
        self.assertEqual(before_integrity, [("ok",)])
        self.assertEqual(before_version, future_version)
        self.assertGreaterEqual(len(before_rows["boards"]), 1)
        self.assertGreaterEqual(len(before_rows["objects"]), 1)
        self.assertGreaterEqual(len(before_rows["students"]), 1)

        with self.assertRaisesRegex(RuntimeError, "не поддерживает формат базы"):
            Store(future)

        after_integrity, after_version, after_schema, after_rows = snapshot_db(future)
        self.assertEqual(after_integrity, [("ok",)])
        self.assertEqual(after_version, future_version)
        self.assertEqual(after_schema, before_schema)
        self.assertEqual(after_rows, before_rows)

    def test_migration_eleven_to_twelve_preserves_root_invite_and_ignores_lesson_copy(self):
        old = self.database.parent / "v11.sqlite3"
        lesson = self.teacher.call(self.path + "/lessons", {"title": "Степени", "day": "2026-12-15"})["id"]
        root_invite = self.teacher.call(self.path + "/sync")["invite"]
        with closing(sqlite3.connect(self.database)) as before, closing(sqlite3.connect(old)) as db:
            before.backup(db)
            # Simulate pre-v12 database where lesson row had a copy of root's invite.
            db.execute("UPDATE boards SET invite=? WHERE id=?", (root_invite, lesson))
            db.execute("DROP TABLE IF EXISTS schedule_lessons")
            db.execute("DROP TABLE IF EXISTS schedule_entries")
            db.execute("DROP TABLE guest_links")
            db.execute("DROP INDEX boards_invite")
            db.execute("PRAGMA user_version=11")
        with serve(old) as address:
            teacher = Client(address)
            teacher.call("/api/login", {"password": PASSWORD})
            root_guest = Client(address, root_invite)
            self.assertEqual(root_guest.call(self.path + "/sync")["scope"], "board")
            self.assertEqual(root_guest.call(f"/api/boards/{lesson}/sync")["scope"], "board")
            # Rotate root invite; copied invite still sitting on lesson row MUST NOT authenticate.
            new_invite = teacher.call(self.path + "/invite", {})["invite"]
            self.assertNotEqual(new_invite, root_invite)
            self.assert_http(403, lambda: root_guest.call(self.path + "/sync"))
            self.assert_http(403, lambda: root_guest.call(f"/api/boards/{lesson}/sync"))
            # Create lesson-only link and verify cascading cleanup on lesson delete.
            created = teacher.call(self.path + "/invite", {
                "action": "create", "scope": "lesson", "lesson": lesson, "mode": "view",
            })["link"]
            self.assertEqual(Client(address, created["token"]).call(f"/api/boards/{lesson}/sync")["mode"], "view")
            teacher.call(f"/api/boards/{lesson}/delete", {})
            self.assertEqual(len(teacher.call(self.path + "/invite")["links"]), 1)
        with Store(old).connect() as db:
            self.assertEqual(db.execute("PRAGMA user_version").fetchone()[0], DATABASE_VERSION)
            self.assertEqual(db.execute("SELECT count(*) FROM guest_links").fetchone()[0], 0)

    def test_assignment_guest_link_revocation_rollback_and_archive(self):
        bob, bob_client = self.register("bob")
        lesson = self.teacher.call(self.path + "/lessons", {"title": "Функции", "day": "2026-12-16"})["id"]
        lesson_path = "/api/boards/" + lesson

        default_token = self.teacher.call(self.path + "/sync")["invite"]
        extra_lesson = self.teacher.call(self.path + "/invite", {
            "action": "create", "scope": "lesson", "lesson": lesson, "mode": "view",
        })["link"]
        self.assertEqual(self.teacher.call(self.path + "/assignment")["activeLinkCount"], 2)

        default_guest = Client(self.base, default_token)
        lesson_guest = Client(self.base, extra_lesson["token"])
        self.assertEqual(default_guest.call(self.path + "/sync")["scope"], "board")
        self.assertEqual(lesson_guest.call(lesson_path + "/sync")["mode"], "view")

        # Invalid assignment with revokeGuestLinks=True fails cleanly and preserves existing links.
        self.assert_http(400, lambda: self.teacher.call(self.path + "/assignment", {
            "student": identity(), "revokeGuestLinks": True,
        }))
        self.assert_http(400, lambda: self.teacher.call(self.path + "/assignment", {
            "student": bob, "revokeGuestLinks": "yes",
        }))
        self.assertEqual(self.teacher.call(self.path + "/assignment")["student"]["id"], self.alice)
        self.assertEqual(default_guest.call(self.path + "/sync")["scope"], "board")
        self.assertEqual(lesson_guest.call(lesson_path + "/sync")["mode"], "view")

        # Changing student WITHOUT revokeGuestLinks keeps guest links working while evicting Alice.
        keep_result = self.teacher.call(self.path + "/assignment", {"student": bob, "revokeGuestLinks": False})
        self.assertFalse(keep_result["revokedGuestLinks"])
        self.assert_http(403, lambda: self.student.call(self.path + "/sync"))
        self.assertEqual(bob_client.call(self.path + "/sync")["student"], bob)
        self.assertEqual(default_guest.call(self.path + "/sync")["scope"], "board")
        self.assertEqual(lesson_guest.call(lesson_path + "/sync")["mode"], "view")

        # Unassigning WITH revokeGuestLinks=True atomically revokes ALL family links and wakes blocked HTTP syncs.
        root_state = default_guest.call(self.path + "/sync")
        lesson_state = lesson_guest.call(lesson_path + "/sync")
        with ThreadPoolExecutor(max_workers=2) as pool:
            f_root = pool.submit(default_guest.call, f"{self.path}/sync?after={root_state['cursor']}&live={root_state['live']}")
            f_lesson = pool.submit(lesson_guest.call, f"{lesson_path}/sync?after={lesson_state['cursor']}&live={lesson_state['live']}")
            time.sleep(0.05)
            revoked = self.teacher.call(self.path + "/assignment", {"student": None, "revokeGuestLinks": True})
            self.assertTrue(revoked["revokedGuestLinks"])
            self.assertNotEqual(revoked["invite"], default_token)
            self.assert_http(403, lambda: f_root.result(timeout=2))
            self.assert_http(403, lambda: f_lesson.result(timeout=2))
        self.assertEqual(self.teacher.call(self.path + "/assignment")["activeLinkCount"], 1)

        # Archiving a student revokes BOTH default and extra guest links across the family.
        self.teacher.call(self.path + "/assignment", {"student": bob})
        extra_after = self.teacher.call(self.path + "/invite", {
            "action": "create", "scope": "lesson", "lesson": lesson, "mode": "edit",
        })["link"]
        bob_default = self.teacher.call(self.path + "/sync")["invite"]
        self.teacher.call(f"/api/students/{bob}/archive", {})
        self.assert_http(403, lambda: Client(self.base, bob_default).call(self.path + "/sync"))
        self.assert_http(403, lambda: Client(self.base, extra_after["token"]).call(lesson_path + "/sync"))
        self.assertEqual(len(self.teacher.call(self.path + "/invite")["links"]), 1)

    def _upload_self_study_file(self, client, metadata, content, content_type=SELF_STUDY_FILE_CONTENT_TYPE,
                                extra_headers=None, length_override=None):
        encoded = json.dumps(metadata).encode()
        payload = len(encoded).to_bytes(4, "big") + encoded + content
        headers = {"Content-Type": content_type, **(extra_headers or {})}
        if length_override is not None:
            headers["Content-Length"] = str(length_override)
        request = Request(self.base + "/api/teacher/self-study/files", payload, headers)
        with client.http.open(request) as response:
            return response.status, json.load(response)

    def test_self_study_tracks_topics_validation_reorder_and_delete(self):
        endpoint = "/api/teacher/self-study"
        save_track = endpoint + "/tracks"
        self.assertEqual(self.teacher.call(endpoint), {"tracks": [], "materials": []})

        english_id = identity()
        t1, t2, t3 = identity(), identity(), identity()
        created = self.teacher.call(save_track, {
            "id": english_id,
            "revision": 0,
            "title": "  Английский  ",
            "goal": "  Уровень B2  ",
            "topics": [
                {
                    "id": t1, "title": "Времена", "description": "Повторить", "notes": "Конспект 1",
                    "nextStep": "Сделать 10 задач", "status": "next", "due": "2026-12-25",
                },
                {
                    "id": t2, "title": "Аудирование", "description": "Подкасты", "notes": "",
                    "nextStep": "", "status": "next", "due": "2026-12-20",
                },
            ],
        })
        # First next topic is automatically promoted to current.
        self.assertEqual(created["track"]["title"], "Английский")
        self.assertEqual(created["track"]["goal"], "Уровень B2")
        self.assertEqual(created["track"]["revision"], 1)
        self.assertEqual([t["status"] for t in created["track"]["topics"]], ["current", "next"])

        # Attach a link and a file to t1, plus a general library link.
        topic_link_id = identity()
        topic_file_id = identity()
        lib_link_id = identity()
        pdf_bytes = synthetic_pdf("self-study")
        self.teacher.call(endpoint + "/links", {
            "id": topic_link_id, "topicId": t1, "title": "Статья", "description": "Грамматика",
            "url": "https://example.org/grammar?part=1",
        })
        status, uploaded = self._upload_self_study_file(
            self.teacher,
            {"id": topic_file_id, "topicId": t1, "title": "Шпаргалка", "description": "PDF", "filename": "notes.pdf"},
            pdf_bytes,
        )
        self.assertEqual(status, 201)
        self.assertEqual(uploaded["material"]["topicId"], t1)
        self.teacher.call(endpoint + "/links", {
            "id": lib_link_id, "topicId": None, "title": "Словарь", "description": "",
            "url": "http://example.org/dict",
        })

        # Second track with empty topics and cross-track topic ID conflict check.
        methods_id = identity()
        methods_created = self.teacher.call(save_track, {
            "id": methods_id, "revision": 0, "title": "Методика преподавания", "goal": "", "topics": [],
        })
        methods_rev = methods_created["track"]["revision"]
        self.assert_http(409, lambda: self.teacher.call(save_track, {
            "id": methods_id, "revision": methods_rev, "title": "Методика преподавания", "goal": "",
            "topics": [{"id": t1, "title": "Чужая тема", "status": "current"}],
        }))
        self.assert_http(409, lambda: self.teacher.call(f"{save_track}/{methods_id}/topics", {
            "revision": methods_rev, "id": t1, "title": "Чужая тема", "status": "current", "position": 0,
        }))

        # Validation failures: missing/bad revision, multiple current, invalid due date, empty title, duplicate IDs, bad status.
        eng_rev = created["track"]["revision"]
        bad_payloads = [
            {"id": "not-uuid", "revision": 0, "title": "A", "topics": []},
            {"id": english_id, "title": "A", "topics": []},
            {"id": english_id, "revision": -1, "title": "A", "topics": []},
            {"id": english_id, "revision": eng_rev, "title": "   ", "topics": []},
            {"id": english_id, "revision": eng_rev, "title": "A", "goal": "x" * 501, "topics": []},
            {"id": english_id, "revision": eng_rev, "title": "A", "topics": [
                {"id": t1, "title": "1", "status": "current"},
                {"id": t2, "title": "2", "status": "current"},
            ]},
            {"id": english_id, "revision": eng_rev, "title": "A", "topics": [{"id": t1, "title": "1", "status": "next", "due": ""}]},
            {"id": english_id, "revision": eng_rev, "title": "A", "topics": [{"id": t1, "title": "1", "status": "next", "due": "2026-02-30"}]},
            {"id": english_id, "revision": eng_rev, "title": "A", "topics": [{"id": t1, "title": "1", "status": "unknown"}]},
            {"id": english_id, "revision": eng_rev, "title": "A", "topics": [
                {"id": t1, "title": "1", "status": "next"},
                {"id": t1, "title": "2", "status": "next"},
            ]},
            {"id": english_id, "revision": eng_rev, "title": "A", "topics": [{"id": t1, "title": "1", "status": "next", "extra": 1}]},
        ]
        for bad in bad_payloads:
            self.assert_http(400, lambda: self.teacher.call(save_track, bad))

        # Reorder t2 before t1 and add t3 — attachments on t1 MUST remain attached!
        reordered = self.teacher.call(save_track, {
            "id": english_id,
            "revision": eng_rev,
            "title": "Английский",
            "goal": "Уровень B2",
            "topics": [
                {"id": t2, "title": "Аудирование", "description": "Подкасты", "notes": "Запись 2",
                 "nextStep": "Слушать 15 мин", "status": "done", "due": "2026-12-20"},
                {"id": t1, "title": "Времена", "description": "Повторить", "notes": "Конспект 1",
                 "nextStep": "Сделать 10 задач", "status": "current", "due": "2026-12-25"},
                {"id": t3, "title": "Эссе", "description": "", "notes": "",
                 "nextStep": "", "status": "next", "due": None},
            ],
        })
        eng_rev = reordered["track"]["revision"]
        self.assertEqual([t["id"] for t in reordered["track"]["topics"]], [t2, t1, t3])
        by_id = {m["id"]: m for m in reordered["materials"]}
        self.assertEqual(by_id[topic_link_id]["topicId"], t1)
        self.assertEqual(by_id[topic_file_id]["topicId"], t1)

        # Marking all topics done keeps completed track complete (none promoted to current).
        completed = self.teacher.call(save_track, {
            "id": english_id,
            "revision": eng_rev,
            "title": "Английский",
            "goal": "Уровень B2",
            "topics": [dict(t, status="done") for t in reordered["track"]["topics"]],
        })
        eng_rev = completed["track"]["revision"]
        self.assertEqual([t["status"] for t in completed["track"]["topics"]], ["done", "done", "done"])

        # Deleting topic t1 returns its attached materials to the general library (topicId=None).
        after_topic_delete = self.teacher.call(f"{save_track}/{english_id}/topics/{t1}/delete", {
            "revision": eng_rev,
        })
        by_id = {m["id"]: m for m in after_topic_delete["materials"]}
        self.assertIsNone(by_id[topic_link_id]["topicId"])
        self.assertIsNone(by_id[topic_file_id]["topicId"])

        # Attach link to t2, then delete the whole track -> link returns to general library.
        self.teacher.call(endpoint + "/links", {
            "id": topic_link_id, "topicId": t2, "title": "Статья", "description": "Обновлено",
            "url": "https://example.org/updated",
        })
        after_track_delete = self.teacher.call(f"{save_track}/{english_id}/delete", {})
        self.assertEqual([t["id"] for t in after_track_delete["tracks"]], [methods_id])
        by_id = {m["id"]: m for m in after_track_delete["materials"]}
        self.assertIsNone(by_id[topic_link_id]["topicId"])

    def test_self_study_concurrent_revision_conflicts_and_large_cyrillic_notes(self):
        endpoint = "/api/teacher/self-study"
        save_track = endpoint + "/tracks"
        track_id = identity()
        created = self.teacher.call(save_track, {
            "id": track_id, "revision": 0, "title": "Английский", "goal": "B2", "topics": [],
        })
        stale_rev = created["track"]["revision"]

        # Tab A adds a topic and attaches a link to it (revision advances 1 -> 2).
        topic_a = identity()
        link_a = identity()
        added = self.teacher.call(f"{save_track}/{track_id}/topics", {
            "revision": stale_rev, "id": topic_a, "title": "Тема из вкладки А",
            "description": "", "notes": "Важный конспект", "nextStep": "", "status": "next",
            "due": "2026-12-28", "position": 0,
        })
        cur_rev = added["track"]["revision"]
        self.assertEqual(cur_rev, stale_rev + 1)
        self.assertEqual(added["topic"]["status"], "current")
        self.teacher.call(endpoint + "/links", {
            "id": link_a, "topicId": topic_a, "title": "Ссылка А", "description": "",
            "url": "https://example.org/tab-a",
        })

        # Stale Tab B attempts to rename track (with or without topics) or edit/delete topic -> 409 Conflict!
        self.assert_http(409, lambda: self.teacher.call(save_track, {
            "id": track_id, "revision": stale_rev, "title": "Переименовано в B", "goal": "B2",
        }))
        self.assert_http(409, lambda: self.teacher.call(save_track, {
            "id": track_id, "revision": stale_rev, "title": "Переименовано в B", "goal": "B2", "topics": [],
        }))
        self.assert_http(409, lambda: self.teacher.call(f"{save_track}/{track_id}/topics", {
            "revision": stale_rev, "id": identity(), "title": "Тема из B", "status": "next", "position": 0,
        }))
        self.assert_http(409, lambda: self.teacher.call(f"{save_track}/{track_id}/topics/{topic_a}/delete", {
            "revision": stale_rev,
        }))

        # Verify Tab A's topic and attachment survived untouched.
        state = self.teacher.call(endpoint)
        self.assertEqual([t["id"] for t in state["tracks"][0]["topics"]], [topic_a])
        self.assertEqual(state["materials"][0]["topicId"], topic_a)

        # Metadata-only rename with current revision updates title/goal without touching topics or attachments.
        renamed = self.teacher.call(save_track, {
            "id": track_id, "revision": cur_rev, "title": "Английский C1", "goal": "Свободное чтение",
        })
        cur_rev = renamed["track"]["revision"]
        self.assertEqual(renamed["track"]["title"], "Английский C1")
        self.assertEqual([t["id"] for t in renamed["track"]["topics"]], [topic_a])
        self.assertEqual(renamed["materials"][0]["topicId"], topic_a)

        # Individual topic saves support 70+ topics with max 12,000 Cyrillic chars each (>1.6 MB total) without 413.
        big_notes = "я" * 12000
        for idx in range(1, 70):
            saved = self.teacher.call(f"{save_track}/{track_id}/topics", {
                "revision": cur_rev, "id": identity(), "title": f"Тема {idx}",
                "description": "", "notes": big_notes, "nextStep": "", "status": "next",
                "due": None, "position": idx,
            })
            cur_rev = saved["track"]["revision"]
        full = self.teacher.call(endpoint)
        self.assertEqual(len(full["tracks"][0]["topics"]), 70)
        self.assertEqual(full["tracks"][0]["topics"][-1]["notes"], big_notes)

        # Updating a deleted track with revision > 0 returns 409 rather than resurrecting it.
        self.teacher.call(f"{save_track}/{track_id}/delete", {})
        self.assert_http(409, lambda: self.teacher.call(save_track, {
            "id": track_id, "revision": cur_rev, "title": "Воскрешение", "goal": "",
        }))

    def test_self_study_materials_validation_downloads_and_no_residue(self):
        endpoint = "/api/teacher/self-study"
        pdf_bytes = synthetic_pdf("teacher-private-study")
        png_buffer = BytesIO()
        with Image.new("RGB", (24, 24), "navy") as image:
            image.save(png_buffer, "PNG")
        png_bytes = png_buffer.getvalue()

        # Reject unsafe/invalid URLs including malformed hosts such as https://%zz.
        for bad_url in (
            "javascript:alert(1)", "data:text/html,<script>", "file:///etc/passwd",
            "ftp://example.com/a", "//example.com/a", "http:///missing-host",
            "https://", "http://example.com:99999", "https://example.com:0",
            "https://example.com:", "https://example.com/a b", "",
            "https://%zz", "https://%20", "https://example%2ecom", "https://a..b",
            "https://.example.com", "https://-bad.com", "https://bad_host.com",
            "https://999.999.999.999", "https://[not-ipv6]", "https://[::1%eth0]",
            "https://\\example.com", "https://foo.123", "http:example.com",
        ):
            self.assert_http(400, lambda: self.teacher.call(endpoint + "/links", {
                "id": identity(), "title": "Плохая ссылка", "description": "", "url": bad_url,
            }))
        # Accept valid browser-compatible IDN, IPv4, and IPv6 http(s) URLs.
        valid_ids = []
        for good_url in (
            "https://пример.рф/статья",
            "http://127.0.0.1:8080/notes",
            "http://[::1]:8080/notes",
        ):
            mid = identity()
            valid_ids.append(mid)
            saved_link = self.teacher.call(endpoint + "/links", {
                "id": mid, "title": "Валидная ссылка", "description": "", "url": good_url,
            })
            self.assertEqual(saved_link["material"]["url"], good_url)
        for mid in valid_ids:
            self.teacher.call(f"{endpoint}/materials/{mid}/delete", {})
        # Reject unknown topicId.
        self.assert_http(404, lambda: self.teacher.call(endpoint + "/links", {
            "id": identity(), "topicId": identity(), "title": "Ссылка", "description": "", "url": "https://example.com",
        }))

        # Reject corrupt (including header+EOF-only bogus PDF), wrong content-type, empty, oversized, and unknown-topic file uploads without residue.
        self.assert_http(415, lambda: self._upload_self_study_file(
            self.teacher, {"id": identity(), "title": "Битый", "filename": "bad.pdf"}, b"not a pdf",
        ))
        self.assert_http(415, lambda: self._upload_self_study_file(
            self.teacher, {"id": identity(), "title": "Поддельный PDF", "filename": "fake.pdf"},
            b"%PDF-1.5\ninvalid\n%%EOF\n",
        ))
        self.assert_http(415, lambda: self._upload_self_study_file(
            self.teacher, {"id": identity(), "title": "Тип", "filename": "ok.pdf"}, pdf_bytes,
            content_type="application/octet-stream",
        ))
        self.assert_http(400, lambda: self._upload_self_study_file(
            self.teacher, {"id": identity(), "title": "Пустой", "filename": "empty.pdf"}, b"",
        ))
        self.assert_http(413, lambda: self._upload_self_study_file(
            self.teacher, {"id": identity(), "title": "Большой", "filename": "big.pdf"}, pdf_bytes,
            length_override=MAX_FILE + 64 * 1024,
        ))
        self.assert_http(404, lambda: self._upload_self_study_file(
            self.teacher, {"id": identity(), "topicId": identity(), "title": "Нет темы", "filename": "ok.pdf"},
            pdf_bytes,
        ))
        # Truncated stream (CONTENT_LENGTH larger than delivered bytes) fails cleanly with 400 and no DB residue.
        from desk.web import App
        wsgi_app = App(Store(self.database))
        teacher_cookie = "; ".join(f"{c.name}={c.value}" for c in self.teacher.cookies)
        trunc_meta = json.dumps({"id": identity(), "title": "Обрезан", "filename": "cut.pdf"}).encode()
        trunc_body = len(trunc_meta).to_bytes(4, "big") + trunc_meta + b"%PDF-1.5"
        captured = []
        wsgi_app({
            "REQUEST_METHOD": "POST", "PATH_INFO": "/api/teacher/self-study/files", "QUERY_STRING": "",
            "CONTENT_TYPE": SELF_STUDY_FILE_CONTENT_TYPE, "CONTENT_LENGTH": str(len(trunc_body) + 100),
            "HTTP_COOKIE": teacher_cookie, "wsgi.url_scheme": "http", "wsgi.input": BytesIO(trunc_body),
        }, lambda status, headers: captured.append(status))
        self.assertTrue(captured[0].startswith("400 "), captured)
        self.assertEqual(self.teacher.call(endpoint)["materials"], [])

        # Upload valid PDF and PNG files, verify idempotent retry and conflict detection.
        file_id = identity()
        meta = {"id": file_id, "topicId": None, "title": "Конспект PDF", "description": "Личный файл",
                "filename": "Личный план.pdf"}
        status, first = self._upload_self_study_file(self.teacher, meta, pdf_bytes)
        self.assertEqual(status, 201)
        status, retry = self._upload_self_study_file(self.teacher, meta, pdf_bytes)
        self.assertEqual(status, 200)
        self.assertEqual(first["material"]["id"], retry["material"]["id"])
        self.assert_http(409, lambda: self._upload_self_study_file(
            self.teacher, dict(meta, filename="Другой.png"), png_bytes,
        ))

        # Listing omits binary blobs.
        listing = self.teacher.call(endpoint)
        self.assertEqual(len(listing["materials"]), 1)
        self.assertNotIn("data", listing["materials"][0])
        self.assertNotIn("checksum", listing["materials"][0])

        # Download matches bytes and uses Cache-Control: no-store and attachment disposition.
        download_url = f"{endpoint}/files/{file_id}"
        with self.teacher.http.open(self.base + download_url) as reply:
            self.assertEqual(reply.read(), pdf_bytes)
            self.assertEqual(reply.headers["Content-Type"], "application/pdf")
            self.assertEqual(reply.headers["Cache-Control"], "no-store")
            self.assertIn("attachment;", reply.headers["Content-Disposition"])

        # Delete material and verify download immediately ceases (404).
        self.teacher.call(f"{endpoint}/materials/{file_id}/delete", {})
        self.assertEqual(self.teacher.call(endpoint)["materials"], [])
        self.assert_http(404, lambda: self.teacher.http.open(self.base + download_url))

    def test_self_study_and_homework_storage_quotas_are_independent(self):
        pdf_a = synthetic_pdf("quota-a")
        pdf_b = synthetic_pdf("quota-b")
        quota = len(pdf_a) + 100
        task = self.task(int(time.time()) + 3600)
        attempt = identity()
        student_endpoint = f"/api/student/homework/{task}/files"

        def student_upload(name, data):
            headers = {"X-Desk-File-Name": quote(name), "X-Desk-Attempt": attempt}
            request = Request(self.base + student_endpoint + "/" + identity() + "?upload", data, headers)
            with self.student.http.open(request) as reply:
                return reply.status

        with patch.object(self_study_module, "MAX_TOTAL", quota), patch.object(homework_files_module, "MAX_TOTAL", quota):
            status, _ = self._upload_self_study_file(
                self.teacher, {"id": identity(), "title": "Файл 1", "filename": "one.pdf"}, pdf_a,
            )
            self.assertEqual(status, 201)
            # Second self-study file exceeds self-study quota -> 507.
            self.assert_http(507, lambda: self._upload_self_study_file(
                self.teacher, {"id": identity(), "title": "Файл 2", "filename": "two.pdf"}, pdf_b,
            ))
            # Homework quota is independent and still empty -> student upload succeeds (201).
            self.assertEqual(student_upload("Решение 1.pdf", pdf_a), 201)
            # Second homework file exceeds homework quota -> 507.
            self.assert_http(507, lambda: student_upload("Решение 2.pdf", pdf_b))

    def test_self_study_access_control_isolation_and_persistence_across_relogin(self):
        endpoint = "/api/teacher/self-study"
        track_id, topic_id, link_id, file_id = identity(), identity(), identity(), identity()
        pdf_bytes = synthetic_pdf("secret-teacher-only")

        self.teacher.call(endpoint + "/tracks", {
            "id": track_id, "revision": 0, "title": "Английский", "goal": "Свободное чтение",
            "topics": [{
                "id": topic_id, "title": "Conditionals", "description": "Типы условных",
                "notes": "Секретный конспект преподавателя", "nextStep": "Разобрать 5 примеров",
                "status": "current", "due": "2026-12-30",
            }],
        })
        self.teacher.call(endpoint + "/links", {
            "id": link_id, "topicId": topic_id, "title": "Cambridge Guide",
            "description": "Полезные примеры", "url": "https://example.org/conditionals",
        })
        self._upload_self_study_file(
            self.teacher,
            {"id": file_id, "topicId": topic_id, "title": "Упражнения", "description": "Лист 1",
             "filename": "conditionals.pdf"},
            pdf_bytes,
        )

        # Student, guest, anonymous, and student-role-header clients must all get 401/403 on EVERY endpoint.
        invite = self.teacher.call(self.path + "/sync")["invite"]
        guest = Client(self.base, invite)
        anonymous = Client(self.base)
        for client in (self.student, guest, anonymous):
            self.assert_http(401, lambda: client.call(endpoint))
            self.assert_http(401, lambda: client.call(endpoint + "/tracks", {
                "id": identity(), "revision": 0, "title": "Hack", "topics": [],
            }))
            self.assert_http(401, lambda: client.call(f"{endpoint}/tracks/{track_id}/topics", {
                "revision": 1, "id": identity(), "title": "Hack", "status": "next", "position": 0,
            }))
            self.assert_http(401, lambda: client.call(f"{endpoint}/tracks/{track_id}/topics/{topic_id}/delete", {
                "revision": 1,
            }))
            self.assert_http(401, lambda: client.call(f"{endpoint}/tracks/{track_id}/delete", {}))
            self.assert_http(401, lambda: client.call(endpoint + "/links", {
                "id": identity(), "title": "Hack", "url": "https://example.com",
            }))
            self.assert_http(401, lambda: self._upload_self_study_file(
                client, {"id": identity(), "title": "Hack", "filename": "x.pdf"}, pdf_bytes,
            ))
            self.assert_http(401, lambda: client.http.open(self.base + f"{endpoint}/files/{file_id}"))
            self.assert_http(401, lambda: client.call(f"{endpoint}/materials/{file_id}/delete", {}))

        # Even with a valid teacher cookie, student-role or Bearer header must be rejected with 403.
        for bad_headers in ({"X-Desk-Role": "student"}, {"Authorization": "Bearer " + invite}):
            self.assert_http(403, lambda: self.teacher.http.open(
                Request(self.base + endpoint, headers=bad_headers),
            ))
            self.assert_http(403, lambda: self.teacher.http.open(
                Request(self.base + f"{endpoint}/files/{file_id}", headers=bad_headers),
            ))

        # Student responses must never contain self-study data.
        for student_path in (
            "/api/student",
            "/api/student/cabinet?section=today",
            "/api/student/cabinet?section=plan",
            "/api/student/cabinet?section=profile",
        ):
            text = json.dumps(self.student.call(student_path), ensure_ascii=False)
            for secret in ("Секретный конспект", "Conditionals", "Cambridge Guide", "conditionals.pdf"):
                self.assertNotIn(secret, text)

        # Persistence across teacher logout and fresh login.
        self.teacher.call("/api/logout", {})
        self.assert_http(401, lambda: self.teacher.call(endpoint))
        self.assert_http(401, lambda: self.teacher.http.open(self.base + f"{endpoint}/files/{file_id}"))

        relogged = Client(self.base)
        relogged.call("/api/login", {"password": PASSWORD})
        restored = relogged.call(endpoint)
        self.assertEqual(len(restored["tracks"]), 1)
        self.assertEqual(restored["tracks"][0]["topics"][0]["notes"], "Секретный конспект преподавателя")
        self.assertEqual(restored["tracks"][0]["topics"][0]["nextStep"], "Разобрать 5 примеров")
        self.assertEqual(len(restored["materials"]), 2)
        with relogged.http.open(self.base + f"{endpoint}/files/{file_id}") as reply:
            self.assertEqual(reply.read(), pdf_bytes)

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
        pdf = synthetic_pdf("homework-only")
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
            upload_file(next_attempt, f"Документ {number}.pdf", synthetic_pdf(f"doc-{number}"))
        for number in range(1, 8):
            upload_photo(next_attempt, f"Лист {number}.png", "PNG")
        self.assert_http(409, lambda: upload_file(next_attempt, "Шестой документ.pdf", synthetic_pdf("doc-6")))
        self.student.call(student + "?submit", {"attempt": next_attempt})
        self.assertIn(b"/Count 1", download(self.teacher, teacher + export))
        self.assertIn(b"/Count 7", download(self.teacher, teacher + "/" + next_attempt + "?photos-pdf"))
        self.teacher.call(f"/api/students/homework/{task}/delete", {})
        self.assert_http(404, lambda: download(self.teacher, teacher + export))

    def test_files_are_private_and_submission_history_survives_retry_and_restore(self):
        task = self.task(int(time.time()) + 3600)
        teacher = "/api/students/homework/" + task + "/files"
        student = "/api/student/homework/" + task + "/files"
        pdf = synthetic_pdf("homework-only")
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
        self.assert_http(415, lambda: upload(self.teacher, teacher + "/" + file_id, "fake.pdf", b"%PDF-1.5\ninvalid\n%%EOF\n"))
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
        pdf = synthetic_pdf("homework-status")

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

    def test_schema_v11_migration_backfills_author_created_and_attempt_versions(self):
        legacy_db = self.database.parent / "v10.sqlite3"
        task_a = self.task(int(time.time()) + 3600, "Задание A")
        task_b = self.task(int(time.time()) + 7200, "Задание B")
        pdf = synthetic_pdf("legacy-v10")

        with closing(sqlite3.connect(self.database)) as source, closing(sqlite3.connect(legacy_db)) as db:
            source.backup(db)
            db.execute("PRAGMA foreign_keys=OFF")
            db.execute("DROP TABLE schedule_lessons")
            db.execute("DROP TABLE schedule_entries")
            db.execute("DROP TABLE homework_files")
            db.execute("DROP TABLE homework_attempts")
            db.execute("""
                CREATE TABLE homework_attempts (
                    id TEXT PRIMARY KEY,
                    homework TEXT NOT NULL REFERENCES homework(id) ON DELETE CASCADE,
                    submitted INTEGER NOT NULL DEFAULT 0,
                    comment TEXT NOT NULL DEFAULT '',
                    review TEXT NOT NULL DEFAULT '',
                    status TEXT NOT NULL DEFAULT 'draft',
                    updated INTEGER NOT NULL,
                    review_due INTEGER
                )
            """)
            db.execute("CREATE INDEX homework_attempts_task ON homework_attempts(homework,status)")
            db.execute("""
                CREATE TABLE homework_files (
                    id TEXT PRIMARY KEY,
                    homework TEXT NOT NULL REFERENCES homework(id) ON DELETE CASCADE,
                    attempt TEXT REFERENCES homework_attempts(id) ON DELETE CASCADE,
                    name TEXT NOT NULL,
                    mime TEXT NOT NULL,
                    size INTEGER NOT NULL,
                    checksum TEXT NOT NULL,
                    data BLOB NOT NULL
                )
            """)
            db.execute("CREATE INDEX homework_files_task ON homework_files(homework)")

            draft_a, sub1_a, sub2_a, sub1_b = identity(), identity(), identity(), identity()
            # Insert draft BEFORE submitted attempts to ensure migration still assigns draft last.
            db.execute(
                "INSERT INTO homework_attempts (id,homework,submitted,comment,review,status,updated) VALUES (?,?,?,?,?,?,?)",
                (draft_a, task_a, 0, "", "", "draft", 1700000300),
            )
            db.execute(
                "INSERT INTO homework_attempts (id,homework,submitted,comment,review,status,updated) VALUES (?,?,?,?,?,?,?)",
                (sub2_a, task_a, 1700000200, "Вторая", "", "returned", 1700000250),
            )
            db.execute(
                "INSERT INTO homework_attempts (id,homework,submitted,comment,review,status,updated) VALUES (?,?,?,?,?,?,?)",
                (sub1_a, task_a, 1700000100, "Первая", "Исправьте", "returned", 1700000150),
            )
            db.execute(
                "INSERT INTO homework_attempts (id,homework,submitted,comment,review,status,updated) VALUES (?,?,?,?,?,?,?)",
                (sub1_b, task_b, 1700000400, "B1", "", "submitted", 1700000450),
            )

            teacher_f, student_f1, student_fd = identity(), identity(), identity()
            for fid, hw, att, name in [
                (teacher_f, task_a, None, "Условие.pdf"),
                (student_f1, task_a, sub1_a, "Ответ1.pdf"),
                (student_fd, task_a, draft_a, "Черновик.pdf"),
            ]:
                db.execute(
                    "INSERT INTO homework_files (id,homework,attempt,name,mime,size,checksum,data) VALUES (?,?,?,?,?,?,?,?)",
                    (fid, hw, att, name, "application/pdf", len(pdf), "0" * 64, pdf),
                )
            db.execute("DROP TABLE IF EXISTS schedule_lessons")
            db.execute("DROP TABLE IF EXISTS schedule_entries")
            db.execute("DROP TABLE IF EXISTS guest_links")
            db.execute("DROP INDEX IF EXISTS boards_invite")
            db.execute("PRAGMA user_version=10")
            db.commit()

        with Store(legacy_db).connect() as db:
            self.assertEqual(db.execute("PRAGMA user_version").fetchone()[0], DATABASE_VERSION)
            versions_a = {
                row["id"]: row["version"]
                for row in db.execute("SELECT id,version FROM homework_attempts WHERE homework=?", (task_a,))
            }
            self.assertEqual(versions_a, {sub1_a: 1, sub2_a: 2, draft_a: 3})
            self.assertEqual(
                db.execute("SELECT version FROM homework_attempts WHERE id=?", (sub1_b,)).fetchone()[0], 1,
            )
            files_map = {
                row["id"]: (row["author"], row["created"])
                for row in db.execute("SELECT id,author,created FROM homework_files")
            }
            self.assertEqual(files_map[teacher_f], ("teacher", 0))
            self.assertEqual(files_map[student_f1], ("student", 1700000150))
            self.assertEqual(files_map[student_fd], ("student", 1700000300))

        # Verify live API populates and exposes author, created, version, and limits.
        teacher_files = f"/api/students/homework/{task_a}/files"
        student_files = f"/api/student/homework/{task_a}/files"
        t_file, s_file, att1, att2 = identity(), identity(), identity(), identity()
        before = int(time.time())
        with self.teacher.http.open(Request(
            self.base + teacher_files + "/" + t_file + "?upload", pdf,
            {"X-Desk-File-Name": quote("Материал.pdf")},
        )) as reply:
            uploaded_t = json.load(reply)
        self.assertEqual(uploaded_t["author"], "teacher")
        self.assertGreaterEqual(uploaded_t["created"], before)
        with self.student.http.open(Request(
            self.base + student_files + "/" + s_file + "?upload", pdf,
            {"X-Desk-File-Name": quote("Решение.pdf"), "X-Desk-Attempt": att1},
        )) as reply:
            uploaded_s = json.load(reply)
        self.assertEqual(uploaded_s["author"], "student")
        self.assertGreaterEqual(uploaded_s["created"], before)
        self.student.call(student_files + "?submit", {"attempt": att1})
        self.teacher.call(teacher_files + "?review", {
            "attempt": att1, "status": "returned", "comment": "Доработать",
            "revision": self.teacher.call(teacher_files)["revision"],
        })
        self.student.call(student_files + "?submit", {"attempt": att2, "comment": "Попытка 2"})

        meta = self.student.call(student_files)
        self.assertEqual(meta["limits"], {"maxFile": MAX_FILE, "maxDocuments": homework_files_module.MAX_DOCUMENTS})
        self.assertEqual(meta["files"][0]["author"], "teacher")
        self.assertGreaterEqual(meta["files"][0]["created"], before)
        self.assertEqual([a["version"] for a in meta["attempts"]], [1, 2])
        self.assertEqual(meta["attempts"][0]["files"][0]["author"], "student")
        self.assertGreaterEqual(meta["attempts"][0]["files"][0]["created"], before)

    def test_homework_env_limits_and_self_study_defaults(self):
        # Defaults via authenticated teacher endpoint; student and anonymous rejected.
        self.assertEqual(
            self.teacher.call("/api/students/homework-limits"),
            {"maxFile": 10 * 1024 * 1024, "maxDocuments": 5},
        )
        self.assert_http(401, lambda: self.student.call("/api/students/homework-limits"))
        self.assert_http(401, lambda: Client(self.base).call("/api/students/homework-limits"))

        task = self.task(int(time.time()) + 3600, "Проверка лимитов")
        teacher_files = f"/api/students/homework/{task}/files"
        student_files = f"/api/student/homework/{task}/files"
        small_pdf = synthetic_pdf("small")
        big_pdf = synthetic_pdf("big-" + "x" * 2048)
        self.assertGreater(len(big_pdf), len(small_pdf))
        photo_buf = BytesIO()
        with Image.new("RGB", (20, 20), "green") as img:
            img.save(photo_buf, "PNG")
        small_png = photo_buf.getvalue()

        def upload_hw(client, endpoint, name, data, attempt=None):
            headers = {"X-Desk-File-Name": quote(name)}
            if attempt:
                headers["X-Desk-Attempt"] = attempt
            with client.http.open(Request(self.base + endpoint + "/" + identity() + "?upload", data, headers)) as r:
                return r.status, json.load(r)

        max_file_override = max(len(small_pdf), len(small_png)) + 64
        self.assertLess(max_file_override, len(big_pdf))

        with patch.dict("os.environ", {
            "DESK_HOMEWORK_MAX_FILE": str(max_file_override),
            "DESK_HOMEWORK_MAX_DOCUMENTS": "2",
            "DESK_HOMEWORK_MAX_TOTAL": str(len(small_pdf) * 10 + len(small_png) * 5),
            "DESK_HOMEWORK_DISK_RESERVE": "1024",
        }):
            self.assertEqual(
                self.teacher.call("/api/students/homework-limits"),
                {"maxFile": max_file_override, "maxDocuments": 2},
            )
            self.assertEqual(
                self.student.call(student_files)["limits"],
                {"maxFile": max_file_override, "maxDocuments": 2},
            )
            # Over DESK_HOMEWORK_MAX_FILE -> 413
            self.assert_http(413, lambda: upload_hw(self.teacher, teacher_files, "large.pdf", big_pdf))
            # Up to DESK_HOMEWORK_MAX_DOCUMENTS=2 teacher files succeed, 3rd -> 409
            upload_hw(self.teacher, teacher_files, "t1.pdf", small_pdf)
            upload_hw(self.teacher, teacher_files, "t2.pdf", small_pdf)
            self.assert_http(409, lambda: upload_hw(self.teacher, teacher_files, "t3.pdf", small_pdf))

            # Student documents capped at 2, while student photos remain unlimited!
            draft = identity()
            upload_hw(self.student, student_files, "s1.pdf", small_pdf, draft)
            upload_hw(self.student, student_files, "s2.pdf", small_pdf, draft)
            self.assert_http(409, lambda: upload_hw(self.student, student_files, "s3.pdf", small_pdf, draft))
            for idx in range(4):
                upload_hw(self.student, student_files, f"photo-{idx}.png", small_png, draft)

            # Self-study defaults remain unaffected by DESK_HOMEWORK_* overrides!
            status_ss, _ = self._upload_self_study_file(
                self.teacher,
                {"id": identity(), "title": "Крупный файл", "filename": "big.pdf"},
                big_pdf,
            )
            self.assertEqual(status_ss, 201)

        # Total quota 507 via DESK_HOMEWORK_MAX_TOTAL
        with patch.dict("os.environ", {"DESK_HOMEWORK_MAX_TOTAL": str(len(small_pdf) * 2)}):
            self.assert_http(507, lambda: upload_hw(self.student, student_files, "quota.png", small_png, draft))

        # Disk reserve 507 via DESK_HOMEWORK_DISK_RESERVE + mocked disk_usage
        usage = namedtuple("usage", ["total", "used", "free"])
        with patch.dict("os.environ", {"DESK_HOMEWORK_DISK_RESERVE": "500000"}), patch(
            "desk.homework_files.shutil.disk_usage", return_value=usage(1_000_000, 600_000, 400_000),
        ):
            before_files = set(self.database.parent.iterdir())
            self.assert_http(507, lambda: upload_hw(self.student, student_files, "disk.png", small_png, draft))
            self.assertEqual(set(self.database.parent.iterdir()), before_files)

    def test_homework_file_transactional_replacement(self):
        task = self.task(int(time.time()) + 3600, "Замена файлов")
        other_task = self.task(int(time.time()) + 3600, "Другое задание")
        teacher_files = f"/api/students/homework/{task}/files"
        student_files = f"/api/student/homework/{task}/files"
        other_teacher_files = f"/api/students/homework/{other_task}/files"

        pdf_a = synthetic_pdf("version-a")
        pdf_b = synthetic_pdf("version-b-replacement")
        pdf_c = synthetic_pdf("version-c")
        photo_buf = BytesIO()
        with Image.new("RGB", (24, 24), "red") as img:
            img.save(photo_buf, "PNG")
        png_bytes = photo_buf.getvalue()

        def upload_file(client, endpoint, fid, name, data, *, attempt=None, replace=None):
            headers = {"X-Desk-File-Name": quote(name)}
            if attempt:
                headers["X-Desk-Attempt"] = attempt
            if replace:
                headers["X-Desk-Replace"] = replace
            with client.http.open(Request(self.base + endpoint + "/" + fid + "?upload", data, headers)) as r:
                return r.status, json.load(r)

        def download_bytes(client, url):
            with client.http.open(self.base + url) as r:
                return r.read()

        # Teacher fills capacity (2/2) and replaces at BOTH document capacity AND total storage capacity.
        t1, t2, t1_new = identity(), identity(), identity()
        other_t = identity()
        upload_file(self.teacher, other_teacher_files, other_t, "other.pdf", pdf_a)
        with patch.dict("os.environ", {
            "DESK_HOMEWORK_MAX_DOCUMENTS": "2",
            "DESK_HOMEWORK_MAX_TOTAL": str(len(pdf_a) * 2 + len(pdf_b)),
        }):
            upload_file(self.teacher, teacher_files, t1, "mat1.pdf", pdf_a)
            upload_file(self.teacher, teacher_files, t2, "mat2.pdf", pdf_a)
            # At capacity, adding a 3rd fails
            self.assert_http(409, lambda: upload_file(self.teacher, teacher_files, identity(), "mat3.pdf", pdf_a))
            # Replacing t1 with pdf_b succeeds at capacity (old file excluded from doc count & total quota!)
            status, body = upload_file(self.teacher, teacher_files, t1_new, "mat1-v2.pdf", pdf_b, replace=t1)
            self.assertEqual(status, 201)
            self.assertEqual((body["id"], body["name"], body["author"]), (t1_new, "mat1-v2.pdf", "teacher"))
            # Idempotent retry of same replacement returns 200 without duplicating or 404
            retry_status, retry_body = upload_file(self.teacher, teacher_files, t1_new, "mat1-v2.pdf", pdf_b, replace=t1)
            self.assertEqual(retry_status, 200)
            self.assertEqual(retry_body["id"], t1_new)
            # Old file is gone, new file downloads new bytes
            self.assert_http(404, lambda: download_bytes(self.teacher, teacher_files + "/" + t1))
            self.assertEqual(download_bytes(self.teacher, teacher_files + "/" + t1_new), pdf_b)
            self.assertEqual({f["id"] for f in self.teacher.call(teacher_files)["files"]}, {t1_new, t2})

            # Failed replacements roll back and keep original intact (415 invalid, 507 quota, simulated DB write error)
            self.assert_http(415, lambda: upload_file(
                self.teacher, teacher_files, identity(), "bad.pdf", b"not a pdf", replace=t1_new,
            ))
            huge_pdf = synthetic_pdf("quota-" + "z" * 4096)
            self.assert_http(507, lambda: upload_file(
                self.teacher, teacher_files, identity(), "huge.pdf", huge_pdf, replace=t1_new,
            ))
            full_err = sqlite3.OperationalError("database or disk is full")
            full_err.sqlite_errorcode = sqlite3.SQLITE_FULL
            with patch("desk.homework_files.write_blob", side_effect=full_err):
                self.assert_http(507, lambda: upload_file(
                    self.teacher, teacher_files, identity(), "rollback.pdf", pdf_c, replace=t1_new,
                ))
            self.assertEqual(download_bytes(self.teacher, teacher_files + "/" + t1_new), pdf_b)
            self.assertEqual({f["id"] for f in self.teacher.call(teacher_files)["files"]}, {t1_new, t2})

            # Cross-task replacement is rejected
            self.assert_http(404, lambda: upload_file(
                self.teacher, teacher_files, identity(), "cross.pdf", pdf_a, replace=other_t,
            ))
            self.assertEqual(download_bytes(self.teacher, other_teacher_files + "/" + other_t), pdf_a)

        # File-only homework: replacing the sole material succeeds atomically.
        file_only_task, only_old, only_new = identity(), identity(), identity()
        meta = json.dumps({
            "id": file_only_task, "student": self.alice, "text": "", "due": int(time.time()) + 3600,
            "create": True, "filename": "only.pdf", "attachment": only_old,
        }).encode()
        with self.teacher.http.open(Request(
            self.base + self.path + "/homework-with-file",
            len(meta).to_bytes(4, "big") + meta + pdf_a,
            {"Content-Type": ASSIGNMENT_CONTENT_TYPE, "X-Desk-Client": self.teacher.actor},
        )) as r:
            self.assertEqual(r.status, 200)
        only_endpoint = f"/api/students/homework/{file_only_task}/files"
        st_only, _ = upload_file(self.teacher, only_endpoint, only_new, "only-v2.pdf", pdf_b, replace=only_old)
        self.assertEqual(st_only, 201)
        self.assertEqual([f["id"] for f in self.teacher.call(only_endpoint)["files"]], [only_new])

        # Student draft replacement at capacity, cross-role isolation, and submitted-attempt protection.
        draft = identity()
        s1, s2, sp, s1_new = identity(), identity(), identity(), identity()
        with patch.dict("os.environ", {"DESK_HOMEWORK_MAX_DOCUMENTS": "2"}):
            upload_file(self.student, student_files, s1, "ans1.pdf", pdf_a, attempt=draft)
            upload_file(self.student, student_files, s2, "ans2.pdf", pdf_a, attempt=draft)
            upload_file(self.student, student_files, sp, "snap.png", png_bytes, attempt=draft)
            # Teacher cannot replace student draft file; student cannot replace teacher material
            self.assert_http(404, lambda: upload_file(
                self.teacher, teacher_files, identity(), "steal.pdf", pdf_c, replace=s1,
            ))
            self.assert_http(404, lambda: upload_file(
                self.student, student_files, identity(), "tamper.pdf", pdf_c, attempt=draft, replace=t2,
            ))
            # Student cannot replace a photo with a 3rd document when already at 2/2 documents
            self.assert_http(409, lambda: upload_file(
                self.student, student_files, identity(), "third.pdf", pdf_c, attempt=draft, replace=sp,
            ))
            self.assertEqual(download_bytes(self.student, student_files + "/" + sp), png_bytes)
            # Replacing a draft document with another document succeeds at capacity
            st_rep, _ = upload_file(self.student, student_files, s1_new, "ans1-v2.pdf", pdf_c, attempt=draft, replace=s1)
            self.assertEqual(st_rep, 201)
            st_rep_retry, _ = upload_file(
                self.student, student_files, s1_new, "ans1-v2.pdf", pdf_c, attempt=draft, replace=s1,
            )
            self.assertEqual(st_rep_retry, 200)
            self.assert_http(404, lambda: download_bytes(self.student, student_files + "/" + s1))
            self.assertEqual(download_bytes(self.student, student_files + "/" + s1_new), pdf_c)

        # Once submitted and returned, previous attempt files cannot be replaced.
        self.student.call(student_files + "?submit", {"attempt": draft})
        self.teacher.call(teacher_files + "?review", {
            "attempt": draft, "status": "returned", "comment": "Проверить",
            "revision": self.teacher.call(teacher_files)["revision"],
        })
        draft2 = identity()
        self.assert_http(404, lambda: upload_file(
            self.student, student_files, identity(), "mutate-old.pdf", pdf_a, attempt=draft2, replace=s1_new,
        ))
        self.assertEqual(download_bytes(self.student, student_files + "/" + s1_new), pdf_c)

    def test_homework_file_formats_size_bounds_identical_names_and_truncation(self):
        task = self.task(int(time.time()) + 3600, "Форматы и границы")
        teacher_files = f"/api/students/homework/{task}/files"

        def upload_raw(fid, name, data, length_override=None):
            headers = {"X-Desk-File-Name": quote(name)}
            if length_override is not None:
                headers["Content-Length"] = str(length_override)
            with self.teacher.http.open(Request(self.base + teacher_files + "/" + fid + "?upload", data, headers)) as r:
                return r.status, json.load(r)

        # Valid DOCX succeeds and downloads identically with OOXML MIME.
        good_docx = synthetic_docx("Задача 1")
        docx_id = identity()
        status, meta = upload_raw(docx_id, "Работа.docx", good_docx)
        self.assertEqual(status, 201)
        self.assertEqual(meta["mime"], "application/vnd.openxmlformats-officedocument.wordprocessingml.document")
        with self.teacher.http.open(self.base + teacher_files + "/" + docx_id) as reply:
            self.assertEqual(reply.headers["Content-Type"], meta["mime"])
            self.assertEqual(reply.read(), good_docx)

        # Malformed, encrypted (ZIP-encrypted & OLE2-encrypted), and zip-bomb DOCX -> 415.
        for bad_name, bad_bytes in [
            ("plain.docx", b"not a zip at all"),
            ("truncated.docx", good_docx[:40]),
            ("no-doc.docx", synthetic_docx(missing_part="word/document.xml")),
            ("wrong-ct.docx", synthetic_docx(bad_content_types=True)),
            ("zip-encrypted.docx", synthetic_docx(encrypted=True)),
            ("ole-encrypted.docx", b"\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1" + b"\x00" * 512),
            ("bomb.docx", synthetic_docx(zip_bomb=True)),
        ]:
            self.assert_http(415, lambda n=bad_name, b=bad_bytes: upload_raw(identity(), n, b))

        # Invalid PNG and JPEG bytes -> 415.
        valid_png_buf = BytesIO()
        with Image.new("RGB", (8, 8), "blue") as img:
            img.save(valid_png_buf, "PNG")
        valid_png = valid_png_buf.getvalue()
        valid_jpg_buf = BytesIO()
        with Image.new("RGB", (8, 8), "blue") as img:
            img.save(valid_jpg_buf, "JPEG")
        valid_jpg = valid_jpg_buf.getvalue()
        for bad_name, bad_bytes in [
            ("garbage.png", b"not-a-png-file"),
            ("no-iend.png", valid_png[:-12]),
            ("spoofed.png", valid_jpg),
            ("garbage.jpg", b"not-a-jpeg-file"),
            ("no-eoi.jpg", valid_jpg[:-2]),
            ("spoofed.jpeg", valid_png),
        ]:
            self.assert_http(415, lambda n=bad_name, b=bad_bytes: upload_raw(identity(), n, b))

        # Size bounds: 0-byte -> 400, > MAX_FILE -> 413.
        self.assert_http(400, lambda: upload_raw(identity(), "empty.pdf", b""))
        self.assert_http(413, lambda: upload_raw(
            identity(), "oversized.pdf", synthetic_pdf("over"), length_override=MAX_FILE + 1,
        ))

        # Identical filenames produce distinct IDs and distinct downloadable contents.
        pdf1 = synthetic_pdf("same-name-first")
        pdf2 = synthetic_pdf("same-name-second")
        self.assertNotEqual(pdf1, pdf2)
        same1, same2 = identity(), identity()
        upload_raw(same1, "Лист.pdf", pdf1)
        upload_raw(same2, "Лист.pdf", pdf2)
        self.assertEqual([f["name"] for f in self.teacher.call(teacher_files)["files"] if f["name"] == "Лист.pdf"],
                         ["Лист.pdf", "Лист.pdf"])
        with self.teacher.http.open(self.base + teacher_files + "/" + same1) as r1:
            self.assertEqual(r1.read(), pdf1)
        with self.teacher.http.open(self.base + teacher_files + "/" + same2) as r2:
            self.assertEqual(r2.read(), pdf2)

        # Truncated upload fails cleanly with 400, zero DB rows added, and zero leftover temp files.
        from desk.web import App

        app = App(Store(self.database, PASSWORD))
        token = next(c.value for c in self.teacher.cookies if c.name == "desk_session")
        before_dir = set(self.database.parent.iterdir())
        with Store(self.database).connect() as db:
            before_count = db.execute("SELECT count(*) FROM homework_files").fetchone()[0]
        trunc_id = identity()
        captured = []
        body_iter = app(
            {
                "REQUEST_METHOD": "POST",
                "PATH_INFO": teacher_files + "/" + trunc_id,
                "QUERY_STRING": "upload",
                "CONTENT_LENGTH": str(len(pdf1) + 512),
                "HTTP_COOKIE": f"desk_session={token}",
                "HTTP_X_DESK_FILE_NAME": quote("Обрезанный.pdf"),
                "wsgi.url_scheme": "http",
                "wsgi.input": BytesIO(pdf1),
            },
            lambda status_line, headers: captured.append(status_line),
        )
        list(body_iter)
        self.assertTrue(captured and captured[0].startswith("400 "), captured)
        self.assertEqual(set(self.database.parent.iterdir()), before_dir)
        with Store(self.database).connect() as db:
            self.assertEqual(db.execute("SELECT count(*) FROM homework_files").fetchone()[0], before_count)

    def test_guest_bearer_invite_rejected_for_homework_files_and_revised_due_rearms_reminder(self):
        now = int(time.time())
        due_initial = now + 3600
        due_revised = now + 7200
        task = self.task(due_initial, "Приватность и напоминание")
        teacher_files = f"/api/students/homework/{task}/files"
        student_files = f"/api/student/homework/{task}/files"
        pdf = synthetic_pdf("private-material")
        file_id = identity()
        with self.teacher.http.open(Request(
            self.base + teacher_files + "/" + file_id + "?upload", pdf,
            {"X-Desk-File-Name": quote("Приватный.pdf")},
        )) as reply:
            self.assertEqual(reply.status, 201)

        # Guest with valid Bearer invite token can access board sync, but is denied all homework file routes!
        invite = self.teacher.call(self.path + "/sync")["invite"]
        guest = Client(self.base, invite)
        self.assertEqual(guest.call(self.path + "/sync")["title"], "Урок 1")
        for target_path in (
            student_files + "/" + file_id,
            teacher_files + "/" + file_id,
            student_files,
            teacher_files,
            "/api/students/homework-limits",
        ):
            self.assert_http(401, lambda p=target_path: guest.http.open(Request(
                self.base + p, headers={"Authorization": "Bearer " + invite},
            )))
        # Even alongside a teacher session cookie, Bearer invite header is rejected with 403 on teacher routes.
        self.assert_http(403, lambda: self.teacher.http.open(Request(
            self.base + teacher_files + "/" + file_id, headers={"Authorization": "Bearer " + invite},
        )))

        # Reminder re-arming with revised due date on return:
        # 1. Initial reminder fires once.
        code = self.bind()
        self.student.call("/api/student/phone/confirm", {"code": code})
        sent_messages = []
        store = Store(self.database)
        self.assertEqual(send_reminders(store, lambda *args: sent_messages.append(args), now=now), 1)
        self.assertEqual(send_reminders(store, lambda *args: sent_messages.append(args), now=now), 0)
        self.assertEqual(len(sent_messages), 1)

        # 2. Student submits -> no reminder.
        attempt = identity()
        self.student.call(student_files + "?submit", {"attempt": attempt, "comment": "Сдаю"})
        self.assertEqual(send_reminders(store, lambda *args: sent_messages.append(args), now=now), 0)

        # 3. Teacher returns with revised future due date inside REMINDER_LEAD -> re-arms exactly one reminder!
        rev = self.teacher.call(teacher_files)["revision"]
        returned = self.teacher.call(teacher_files + "?review", {
            "attempt": attempt, "status": "returned", "comment": "Поправьте решение", "due": due_revised, "revision": rev,
        })
        self.assertEqual((returned["status"], returned["due"]), ("returned", due_revised))
        with store.connect() as db:
            self.assertEqual(db.execute("SELECT reminder FROM homework WHERE id=?", (task,)).fetchone()[0], "pending")
        self.assertEqual(send_reminders(store, lambda *args: sent_messages.append(args), now=now), 1)
        self.assertEqual(send_reminders(store, lambda *args: sent_messages.append(args), now=now), 0)
        self.assertEqual(len(sent_messages), 2)

    def test_edit_text_only_homework_to_file_only_atomically(self):
        due = int(time.time()) + 3600
        task = self.task(due, "Исходный текст")
        attachment = identity()
        pdf = synthetic_pdf("converted-file-only")

        def edit_with_file(content, **fields):
            metadata = json.dumps({
                "id": task, "create": False, "student": self.alice, "text": "", "due": due + 600,
                "filename": "Только-файл.pdf", "attachment": attachment, **fields,
            }).encode()
            headers = {"Content-Type": ASSIGNMENT_CONTENT_TYPE, "X-Desk-Client": self.teacher.actor}
            request = Request(self.base + self.path + "/homework-with-file",
                              len(metadata).to_bytes(4, "big") + metadata + content, headers)
            with self.teacher.http.open(request) as response:
                return json.load(response)

        # Invalid PDF must fail with 415 and preserve the original text-only assignment.
        self.assert_http(415, lambda: edit_with_file(b"not-a-pdf"))
        before = self.teacher.call(self.path + "/homework")["homework"]
        self.assertEqual([(item["id"], item["text"], item["material_name"]) for item in before],
                         [(task, "Исходный текст", None)])

        # Valid PDF atomically clears text and attaches the file in one request, and is retry-idempotent.
        self.assertEqual(edit_with_file(pdf), {"id": task})
        self.assertEqual(edit_with_file(pdf), {"id": task})
        after = self.teacher.call(self.path + "/homework")["homework"]
        self.assertEqual([(item["id"], item["text"], item["material_name"]) for item in after],
                         [(task, "", "Только-файл.pdf")])
        meta = self.teacher.call(f"/api/students/homework/{task}/files")
        self.assertEqual([f["id"] for f in meta["files"]], [attachment])

    def test_schema_v12_migration_preserves_existing_data_and_creates_schedule_tables(self):
        legacy_db = self.database.parent / "v11.sqlite3"
        topic_id = identity()
        self.teacher.call(f"/api/students/{self.alice}/plan", {
            "revision": 0,
            "topics": [{"id": topic_id, "title": "Дроби", "description": "", "status": "current"}],
        })
        task = self.task(int(time.time()) + 3600, "Сохранить при миграции v12")
        with closing(sqlite3.connect(self.database)) as source, closing(sqlite3.connect(legacy_db)) as db:
            source.backup(db)
            db.execute("PRAGMA foreign_keys=OFF")
            db.execute("DROP TABLE schedule_lessons")
            db.execute("DROP TABLE schedule_entries")
            db.execute("PRAGMA user_version=12")
            db.commit()

        with Store(legacy_db).connect() as db:
            self.assertEqual(db.execute("PRAGMA user_version").fetchone()[0], DATABASE_VERSION)
            self.assertEqual([tuple(r) for r in db.execute("PRAGMA integrity_check").fetchall()], [("ok",)])
            self.assertEqual(db.execute("SELECT count(*) FROM schedule_entries").fetchone()[0], 0)
            self.assertEqual(db.execute("SELECT count(*) FROM schedule_lessons").fetchone()[0], 0)
            self.assertEqual(db.execute("SELECT text FROM homework WHERE id=?", (task,)).fetchone()[0],
                             "Сохранить при миграции v12")
            self.assertEqual(db.execute("SELECT student FROM board_students WHERE board=?", (self.board,)).fetchone()[0],
                             self.alice)
            plan_row = db.execute("SELECT topics FROM study_plans WHERE student=?", (self.alice,)).fetchone()
            self.assertEqual(json.loads(plan_row["topics"])[0]["title"], "Дроби")

    def test_schedule_crud_validation_and_role_access_control(self):
        from datetime import datetime, timedelta, timezone
        msk = timezone(timedelta(hours=3))
        starts_at = int(datetime(2026, 12, 20, 16, 30, tzinfo=msk).timestamp())
        bob, bob_client = self.register("bob")
        bob_board = self.teacher.call("/api/boards", {"title": "Доска Боба"})["id"]
        self.teacher.call(f"/api/boards/{bob_board}/assignment", {"student": bob})
        unassigned_board = self.teacher.call("/api/boards", {"title": "Свободная доска"})["id"]
        child_lesson = self.teacher.call(self.path + "/lessons", {"title": "Урок 1", "day": "2026-12-17"})["id"]

        # Create dated and weekly entries.
        dated = self.teacher.call("/api/teacher/schedule", {
            "student": self.alice, "board": self.board, "starts_at": starts_at,
            "duration_minutes": 60, "topic": "  Квадратные уравнения  ", "note": "  Личная заметка учителя  ",
        })
        self.assertEqual(dated["student"], self.alice)
        self.assertEqual(dated["student_name"], "Alice")
        self.assertEqual(dated["board"], self.board)
        self.assertEqual(dated["board_title"], "Урок 1")
        self.assertEqual(dated["starts_at"], starts_at)
        self.assertEqual(dated["occurs_at"], starts_at)
        self.assertIsNone(dated["weekday"])
        self.assertIsNone(dated["time"])
        self.assertEqual(dated["duration_minutes"], 60)
        self.assertEqual(dated["topic"], "Квадратные уравнения")
        self.assertEqual(dated["note"], "Личная заметка учителя")
        self.assertIsNone(dated["lesson"])

        weekly = self.teacher.call("/api/teacher/schedule", {
            "student": bob, "board": None, "weekday": 2, "time": "18:00",
            "duration_minutes": 90, "topic": "Геометрия", "note": "Проверить задачи",
        })
        self.assertEqual((weekly["weekday"], weekly["time"], weekly["starts_at"]), (2, "18:00", None))
        self.assertEqual(len(self.teacher.call("/api/teacher/schedule")["entries"]), 2)

        # Update dated entry -> weekly and change fields.
        updated = self.teacher.call("/api/teacher/schedule/" + dated["id"], {
            "student": self.alice, "board": self.board, "weekday": 4, "time": "17:15",
            "duration_minutes": 45, "topic": "Логарифмы", "note": "Секрет учителя",
        })
        self.assertEqual((updated["id"], updated["weekday"], updated["time"], updated["starts_at"]),
                         (dated["id"], 4, "17:15", None))
        self.assertEqual((updated["duration_minutes"], updated["topic"], updated["note"]),
                         (45, "Логарифмы", "Секрет учителя"))

        # Validation failures.
        archived_id, _ = self.register("archived_user")
        self.teacher.call(f"/api/students/{archived_id}/archive", {})
        bad_payloads = [
            {"student": "not-uuid", "starts_at": starts_at, "duration_minutes": 60},
            {"student": identity(), "starts_at": starts_at, "duration_minutes": 60},
            {"student": archived_id, "starts_at": starts_at, "duration_minutes": 60},
            {"student": self.alice, "board": bob_board, "starts_at": starts_at, "duration_minutes": 60},
            {"student": self.alice, "board": unassigned_board, "starts_at": starts_at, "duration_minutes": 60},
            {"student": self.alice, "board": child_lesson, "starts_at": starts_at, "duration_minutes": 60},
            {"student": self.alice, "starts_at": starts_at, "weekday": 1, "time": "10:00", "duration_minutes": 60},
            {"student": self.alice, "duration_minutes": 60},
            {"student": self.alice, "starts_at": 0, "duration_minutes": 60},
            {"student": self.alice, "starts_at": True, "duration_minutes": 60},
            {"student": self.alice, "weekday": 0, "time": "10:00", "duration_minutes": 60},
            {"student": self.alice, "weekday": 8, "time": "10:00", "duration_minutes": 60},
            {"student": self.alice, "weekday": 1, "time": "25:00", "duration_minutes": 60},
            {"student": self.alice, "weekday": 1, "time": "9:00", "duration_minutes": 60},
            {"student": self.alice, "starts_at": starts_at, "duration_minutes": 0},
            {"student": self.alice, "starts_at": starts_at, "duration_minutes": 481},
            {"student": self.alice, "starts_at": starts_at, "duration_minutes": True},
            {"student": self.alice, "starts_at": starts_at, "duration_minutes": 60, "topic": "a" * 101},
            {"student": self.alice, "starts_at": starts_at, "duration_minutes": 60, "note": "a" * 2001},
        ]
        for bad in bad_payloads:
            self.assert_http(400, lambda: self.teacher.call("/api/teacher/schedule", bad))

        # Access control: anonymous, student, guest, and teacher with student role / bearer headers.
        invite = self.teacher.call(self.path + "/sync")["invite"]
        guest = Client(self.base, invite)
        anonymous = Client(self.base)
        entry_id = dated["id"]
        for client in (anonymous, self.student, bob_client, guest):
            self.assert_http(401, lambda: client.call("/api/teacher/schedule"))
            # Even with non-JSON / empty body, auth runs before input parsing -> 401!
            for route in (
                "/api/teacher/schedule",
                f"/api/teacher/schedule/{entry_id}",
                f"/api/teacher/schedule/{entry_id}/delete",
                f"/api/teacher/schedule/{entry_id}/start",
            ):
                self.assert_http(401, lambda: client.http.open(Request(self.base + route, b"not-json", method="POST")))

        # Teacher session with X-Desk-Role: student or Authorization: Bearer -> 403 before body parsing.
        for extra in ({"X-Desk-Role": "student"}, {"Authorization": "Bearer " + invite}):
            self.assert_http(403, lambda: self.teacher.http.open(Request(self.base + "/api/teacher/schedule", headers=extra)))
            self.assert_http(403, lambda: self.teacher.http.open(Request(
                self.base + f"/api/teacher/schedule/{entry_id}/delete", b"not-json", headers=extra, method="POST",
            )))

        # Private teacher notes must not leak to student portal or student cabinet.
        for student_path in ("/api/student", "/api/student/cabinet?section=today", "/api/student/cabinet?section=boards"):
            payload = self.student.call(student_path)
            self.assertNotIn("Секрет учителя", json.dumps(payload, ensure_ascii=False))
            self.assertNotIn("schedule", payload)

        # Delete entry.
        self.assertEqual(self.teacher.call(f"/api/teacher/schedule/{entry_id}/delete", {}), {})
        self.assert_http(404, lambda: self.teacher.call(f"/api/teacher/schedule/{entry_id}/delete", {}))
        self.assertEqual([e["id"] for e in self.teacher.call("/api/teacher/schedule")["entries"]], [weekly["id"]])

    def test_schedule_recurrence_ordering_launch_reassignment_and_delete_preserves_lessons(self):
        from datetime import datetime, timedelta, timezone
        msk = timezone(timedelta(hours=3))
        # Thursday 2026-12-17 10:00 MSK
        fixed_now = int(datetime(2026, 12, 17, 10, 0, tzinfo=msk).timestamp())
        yesterday_ts = int(datetime(2026, 12, 16, 23, 59, tzinfo=msk).timestamp())
        today_1500 = int(datetime(2026, 12, 17, 15, 0, tzinfo=msk).timestamp())
        friday_1000 = int(datetime(2026, 12, 18, 10, 0, tzinfo=msk).timestamp())
        thu_0900 = int(datetime(2026, 12, 17, 9, 0, tzinfo=msk).timestamp())
        fri_1400 = int(datetime(2026, 12, 18, 14, 0, tzinfo=msk).timestamp())

        bob, _ = self.register("bob")
        clara, _ = self.register("clara")  # Has NO board assigned yet.

        past_entry = self.teacher.call("/api/teacher/schedule", {
            "student": self.alice, "board": self.board, "starts_at": yesterday_ts,
            "duration_minutes": 60, "topic": "Вчерашний",
        })
        today_entry = self.teacher.call("/api/teacher/schedule", {
            "student": self.alice, "board": self.board, "starts_at": today_1500,
            "duration_minutes": 60, "topic": "Сегодня днём",
        })
        weekly_thu = self.teacher.call("/api/teacher/schedule", {
            "student": bob, "board": None, "weekday": 4, "time": "09:00",
            "duration_minutes": 60, "topic": "Четверг утро",
        })
        weekly_fri = self.teacher.call("/api/teacher/schedule", {
            "student": clara, "board": None, "weekday": 5, "time": "14:00",
            "duration_minutes": 45, "topic": "Пятница с нуля",
        })
        dated_fri = self.teacher.call("/api/teacher/schedule", {
            "student": self.alice, "board": None, "starts_at": friday_1000,
            "duration_minutes": 60, "topic": "Пятница утро",
        })

        with patch("desk.cabinet.time.time", return_value=fixed_now):
            today = self.teacher.call("/api/students/cabinet?section=today")
            self.assertEqual(
                [(item["id"], item["occurs_at"], item["lesson"]) for item in today["schedule"]],
                [
                    (weekly_thu["id"], thu_0900, None),
                    (today_entry["id"], today_1500, None),
                    (dated_fri["id"], friday_1000, None),
                    (weekly_fri["id"], fri_1400, None),
                ],
            )
            self.assertNotIn(past_entry["id"], [item["id"] for item in today["schedule"]])
            # Person filter by UUID and by name substring.
            filtered_uuid = self.teacher.call("/api/students/cabinet?section=today&person=" + clara)
            self.assertEqual([item["id"] for item in filtered_uuid["schedule"]], [weekly_fri["id"]])
            self.assertEqual([s["id"] for s in filtered_uuid["students"]], [clara])
            filtered_name = self.teacher.call("/api/students/cabinet?section=today&person=ali")
            self.assertEqual([item["id"] for item in filtered_name["schedule"]], [today_entry["id"], dated_fri["id"]])
            self.assertEqual([s["id"] for s in filtered_name["students"]], [self.alice])

            # Invalid occurs_at rejected with 400.
            self.assert_http(400, lambda: self.teacher.call(f"/api/teacher/schedule/{today_entry['id']}/start", {"occurs_at": friday_1000}))
            self.assert_http(400, lambda: self.teacher.call(f"/api/teacher/schedule/{weekly_thu['id']}/start", {"occurs_at": thu_0900 + 60}))
            self.assert_http(400, lambda: self.teacher.call(f"/api/teacher/schedule/{weekly_thu['id']}/start", {"occurs_at": fri_1400}))

            # One-click launch on explicit board -> creates dated lesson, repeated launch reopens SAME lesson!
            started1 = self.teacher.call(f"/api/teacher/schedule/{today_entry['id']}/start", {"occurs_at": today_1500})
            started2 = self.teacher.call(f"/api/teacher/schedule/{today_entry['id']}/start", {"occurs_at": today_1500})
            self.assertEqual(started1["id"], started2["id"])
            lesson_id = started1["id"]
            board_lessons = self.teacher.call(self.path + "/lessons")["lessons"]
            self.assertEqual([l["id"] for l in board_lessons if l["id"] != self.board], [lesson_id])
            self.assertEqual(board_lessons[0]["title"], "Сегодня днём")
            self.assertEqual(board_lessons[0]["day"], "2026-12-17")
            today_after = self.teacher.call("/api/students/cabinet?section=today")
            self.assertEqual(next(i["lesson"] for i in today_after["schedule"] if i["id"] == today_entry["id"]), lesson_id)

            # One-click launch for student with NO board atomically creates & assigns a root board + dated lesson!
            clara_lesson = self.teacher.call(f"/api/teacher/schedule/{weekly_fri['id']}/start", {"occurs_at": fri_1400})["id"]
            clara_boards = self.teacher.call(f"/api/students/{clara}/homework-boards")["boards"]
            self.assertEqual(len(clara_boards), 1)
            self.assertEqual(clara_boards[0]["title"], "Clara")
            clara_sync = self.teacher.call(f"/api/boards/{clara_lesson}/sync")
            self.assertEqual(clara_sync["root"], clara_boards[0]["id"])
            self.assertEqual(clara_sync["title"], "Пятница с нуля")

            # Deleting schedule entry preserves the created lesson board.
            self.teacher.call(f"/api/teacher/schedule/{today_entry['id']}/delete", {})
            self.assertEqual(self.teacher.call(f"/api/boards/{lesson_id}/sync")["title"], "Сегодня днём")

            # Reassignment rejection: entry pinned to self.board fails with 409 after board reassigned to bob.
            pinned = self.teacher.call("/api/teacher/schedule", {
                "student": self.alice, "board": self.board, "starts_at": friday_1000,
                "duration_minutes": 60, "topic": "Привязанный",
            })
            self.teacher.call(self.path + "/assignment", {"student": bob})
            self.assert_http(409, lambda: self.teacher.call(f"/api/teacher/schedule/{pinned['id']}/start", {"occurs_at": friday_1000}))

            # Reassignment rejection on already-started occurrence too!
            self.teacher.call(f"/api/boards/{clara_boards[0]['id']}/assignment", {"student": None})
            self.assert_http(409, lambda: self.teacher.call(f"/api/teacher/schedule/{weekly_fri['id']}/start", {"occurs_at": fri_1400}))

            # Archived student rejection on start.
            self.teacher.call(f"/api/students/{bob}/archive", {})
            self.assert_http(409, lambda: self.teacher.call(f"/api/teacher/schedule/{weekly_thu['id']}/start", {"occurs_at": thu_0900}))

    def test_cabinet_topic_progress_in_today_and_roster_payloads(self):
        bob, _ = self.register("bob")
        clara, _ = self.register("clara")
        dina, _ = self.register("dina")

        # Alice: 1 done, 1 current, 1 next.
        self.teacher.call(f"/api/students/{self.alice}/plan", {
            "revision": 0,
            "topics": [
                {"id": identity(), "title": "Дроби", "description": "", "status": "done"},
                {"id": identity(), "title": "Уравнения", "description": "", "status": "current"},
                {"id": identity(), "title": "Функции", "description": "", "status": "next"},
            ],
        })
        # Bob: completed plan (2 of 2 done, no current).
        self.teacher.call(f"/api/students/{bob}/plan", {
            "revision": 0,
            "topics": [
                {"id": identity(), "title": "Векторы", "description": "", "status": "done"},
                {"id": identity(), "title": "Матрицы", "description": "", "status": "done"},
            ],
        })
        # Clara: saved empty plan (topics=[]).
        saved_clara = self.teacher.call(f"/api/students/{clara}/plan", {
            "revision": 0,
            "topics": [{"id": identity(), "title": "Временная", "description": "", "status": "current"}],
        })
        self.teacher.call(f"/api/students/{clara}/plan", {"revision": saved_clara["revision"], "topics": []})
        # Dina: no study_plans row at all, and unscheduled!

        expected = {
            self.alice: {"done": 1, "total": 3, "current_title": "Уравнения"},
            bob: {"done": 2, "total": 2, "current_title": None},
            clara: None,
            dina: None,
        }
        today = self.teacher.call("/api/students/cabinet?section=today")
        roster = self.teacher.call("/api/students/cabinet?section=students")
        self.assertEqual({s["id"]: s["progress"] for s in today["students"]}, expected)
        self.assertEqual({s["id"]: s["progress"] for s in roster["items"]}, expected)
        self.assertFalse(today["students_more"])
        self.assertFalse(roster["more"])

        # Student cabinet today payload remains unchanged (no teacher schedule/students keys).
        student_today = self.student.call("/api/student/cabinet?section=today")
        self.assertEqual(set(student_today), {"recent", "homework", "overdue", "resets", "student", "channels"})

        # Pagination on today["students"] and roster with >24 students.
        for i in range(25):
            self.teacher.call("/api/students", {"name": f"Ученик {i:02d}", "username": f"std{i:02d}"})
        today_p1 = self.teacher.call("/api/students/cabinet?section=today&page=1")
        today_p2 = self.teacher.call("/api/students/cabinet?section=today&page=2")
        self.assertEqual(len(today_p1["students"]), 24)
        self.assertTrue(today_p1["students_more"])
        self.assertEqual(len(today_p2["students"]), 5)
        self.assertFalse(today_p2["students_more"])


if __name__ == "__main__":
    unittest.main()
