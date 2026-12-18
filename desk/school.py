import re
import secrets
import threading
import time
import uuid
from datetime import date, datetime

from .cabinet import MOSCOW_TZ, cabinet_data, schedule_occurrences
from .homework_files import HomeworkFiles, homework_status
from .plan import save_plan
from .protocol import TOKEN, ApiError, is_uuid, require, text_field
from .sms import SmsError
from .store import PASSWORD_MIN_LENGTH, SESSION_AGE, check_password, digest, password_record


STUDENT_COOKIE = "desk_student"
USERNAME = re.compile(r"[a-z0-9][a-z0-9._-]{2,39}")
PHONE = re.compile(r"\+[1-9][0-9]{7,14}")
CODE = re.compile(r"[0-9]{6}")
SCHEDULE_TIME = re.compile(r"(?:[01]\d|2[0-3]):[0-5]\d")
MIN_SCHEDULE_TIMESTAMP = 946684800
MAX_SCHEDULE_TIMESTAMP = 253402289999  # 9999-12-31 23:59:59 Moscow time
ENROLLMENT_AGE = 3 * 86400
CODE_AGE = 10 * 60


def student_session(db, student, previous):
    token = secrets.token_urlsafe(32)
    now = int(time.time())
    db.execute("DELETE FROM student_sessions WHERE token=? OR expires<=?", (previous, now))
    db.execute("INSERT INTO student_sessions VALUES (?,?,?)", (digest(token), student, now + SESSION_AGE))
    return token


class School:
    def __init__(self, app, send_sms, messengers):
        self.app = app
        self.store = app.store
        self.files = HomeworkFiles(self)
        self.send_sms = send_sms
        self.messengers = messengers
        self.login_lock = threading.Lock()
        self.failures = []
        self.empty_password = password_record(secrets.token_urlsafe(24))

    def student(self, db, request):
        row = db.execute(
            """SELECT s.id,s.name,s.username,s.phone,s.reminder_channel,s.whatsapp_phone,
                      s.telegram_chat IS NOT NULL AS telegram_linked FROM student_sessions a JOIN students s ON s.id=a.student
               WHERE a.token=? AND a.expires>? AND s.archived=0""",
            (self.app.session_key(request, STUDENT_COOKIE), int(time.time())),
        ).fetchone()
        if row is None:
            raise ApiError(401, "Войдите как ученик.")
        return row

    def route(self, request, method, path):
        if path == "/api/students/homework-limits" and method == "GET":
            with self.store.connect() as db:
                self.app.teacher(db, request)
            return self.app.json(self.files.client_limits())
        file_route = re.fullmatch(r"/api/(student|students)/homework/([^/]+)/files(?:/([^/]+))?", path)
        if file_route:
            role, task, attachment = file_route.groups()
            if is_uuid(task) and (attachment is None or is_uuid(attachment)):
                return self.files.route(request, method, role == "students", task, attachment)
        deletion = re.fullmatch(r"/api/students/homework/([^/]+)/delete", path)
        if method == "POST" and deletion and is_uuid(deletion[1]):
            self.app.body(request)
            with self.store.connect() as db:
                db.execute("BEGIN IMMEDIATE")
                self.app.teacher(db, request)
                db.execute("DELETE FROM homework WHERE id=?", (deletion[1],))
            return self.app.json({})
        homework_boards = re.fullmatch(r"/api/students/([^/]+)/homework-boards", path)
        if method == "GET" and homework_boards and is_uuid(homework_boards[1]):
            with self.store.connect() as db:
                self.app.teacher(db, request)
                rows = db.execute(
                    """SELECT b.id,b.title FROM board_students a
                       JOIN students s ON s.id=a.student JOIN boards b ON b.id=a.board
                       WHERE a.student=? AND s.archived=0 ORDER BY b.updated DESC,b.id""",
                    (homework_boards[1],),
                )
                return self.app.json({"boards": [dict(row) for row in rows]})
        archive = re.fullmatch(r"/api/students/([^/]+)/archive", path)
        if archive and is_uuid(archive[1]) and method == "POST":
            return self.archive(request, archive[1])
        if path in ("/api/students/cabinet", "/api/student/cabinet") and method == "GET":
            return self.cabinet(request, teacher=path.startswith("/api/students/"))
        if path == "/api/students" and method in ("GET", "POST"):
            return self.roster(request, method)
        if path in ("/api/student/login", "/api/student/register", "/api/student/logout") and method == "POST":
            return self.account(request, path.rsplit("/", 1)[1])
        if path == "/api/student/password-reset" and method == "POST":
            return self.request_reset(request)
        reset = re.fullmatch(r"/api/students/password-resets/([^/]+)", path)
        if reset and is_uuid(reset[1]) and method == "POST":
            return self.resolve_reset(request, reset[1])
        if path == "/api/student" and method == "GET":
            return self.portal(request)
        if path == "/api/student/notifications" and method == "POST":
            return self.notifications(request)
        if path in ("/api/student/phone/start", "/api/student/phone/confirm", "/api/student/phone/remove") and method == "POST":
            return self.phone(request, path.rsplit("/", 1)[1])
        plan = re.fullmatch(r"/api/students/([^/]+)/plan", path)
        if plan and is_uuid(plan[1]) and method == "POST":
            with self.store.connect() as db:
                self.app.teacher(db, request)
                return self.app.json(save_plan(db, plan[1], self.app.body(request)))
        profile = re.fullmatch(r"/api/students/([^/]+)/profile", path)
        if profile and is_uuid(profile[1]) and method in ("GET", "POST"):
            return self.profile(request, profile[1], method)
        match = re.fullmatch(r"/api/students/([^/]+)/enrollment", path)
        if match and is_uuid(match[1]) and method == "POST":
            return self.enrollment(request, match[1])
        raise ApiError(404, "Страница не найдена.")

    def roster(self, request, method):
        if method == "GET":
            with self.store.connect() as db:
                self.app.teacher(db, request)
                rows = db.execute(
                    """SELECT s.id,s.name,s.username,s.password IS NOT NULL AS active,r.id AS password_reset
                       FROM students s LEFT JOIN password_reset_requests r ON r.student=s.id WHERE s.archived=0 ORDER BY s.name,s.id"""
                )
                return self.app.json({"students": [dict(row) for row in rows]})
        data = self.app.body(request)
        name, username = data.get("name"), data.get("username")
        require(text_field(name, 100), "Укажите имя ученика.")
        require(isinstance(username, str) and USERNAME.fullmatch(username),
                "Логин должен содержать 3–40 строчных латинских букв, цифр, точек, дефисов или подчёркиваний.")
        student = str(uuid.uuid4())
        with self.store.connect() as db:
            self.app.teacher(db, request)
            result = db.execute(
                "INSERT INTO students (id,name,username) VALUES (?,?,?) ON CONFLICT(username) DO NOTHING",
                (student, name.strip(), username),
            )
            if result.rowcount == 0:
                raise ApiError(409, "Этот логин уже занят.")
        return self.app.json({"id": student}, 201)

    def archive(self, request, student):
        with self.store.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            self.app.teacher(db, request)
            record = db.execute("SELECT archived FROM students WHERE id=?", (student,)).fetchone()
            if record is None:
                raise ApiError(404, "Ученик не найден.")
            if record["archived"]:
                return self.app.json({})

            roots = [row["board"] for row in db.execute("SELECT board FROM board_students WHERE student=?", (student,))]
            family = []
            revoked_digests = []
            for root in roots:
                family.extend(self.store.board_family(db, root))
                _, digests = self.store.revoke_all_guest_links(db, root)
                revoked_digests.extend(digests)
            db.execute("""UPDATE students SET archived=1,password=NULL,enrollment=NULL,enrollment_until=NULL,
                          phone=NULL,telegram_chat=NULL,whatsapp_phone=NULL,reminder_channel='off' WHERE id=?""",
                       (student,))
            for table in ("student_sessions", "password_reset_requests", "telegram_enrollment", "phone_challenges"):
                db.execute(f"DELETE FROM {table} WHERE student=?", (student,))
        self.app.evict_family(family, evict_students=True, keep_student=None, guest_digests=revoked_digests)
        return self.app.json({})

    def profile(self, request, student, method):
        with self.store.connect() as db:
            self.app.teacher(db, request)
            row = db.execute("SELECT name,archived FROM students WHERE id=?", (student,)).fetchone()
            if row is None:
                raise ApiError(404, "Ученик не найден.")
            fields = {"subject": 120, "level": 120, "goals": 2000, "notes": 4000}
            if method == "GET":
                saved = db.execute("SELECT subject,level,goals,notes FROM student_profiles WHERE student=?", (student,)).fetchone()
                return self.app.json({"name": row["name"], **(dict(saved) if saved else dict.fromkeys(fields, "")),
                                      **({"archived": True} if row["archived"] else {})})
            data = self.app.body(request)
            require(text_field(data.get("name"), 100), "Укажите имя ученика.")
            require(all(text_field(data.get(key), limit, allow_empty=True) for key, limit in fields.items()))
            db.execute("UPDATE students SET name=? WHERE id=?", (data["name"].strip(), student))
            db.execute(
                """INSERT INTO student_profiles VALUES (?,?,?,?,?) ON CONFLICT(student) DO UPDATE SET
                   subject=excluded.subject,level=excluded.level,goals=excluded.goals,notes=excluded.notes""",
                (student, *(data[key].strip() for key in fields)),
            )
        return self.app.json({})

    @staticmethod
    def issue_enrollment(db, student):
        token = secrets.token_urlsafe(32)
        update = db.execute("UPDATE students SET enrollment=?,enrollment_until=? WHERE id=? AND archived=0",
                            (digest(token), int(time.time()) + ENROLLMENT_AGE, student))
        if update.rowcount == 0:
            raise ApiError(404, "Ученик не найден.")
        return token

    def enrollment(self, request, student):
        self.app.body(request)
        with self.store.connect() as db:
            self.app.teacher(db, request)
            token = self.issue_enrollment(db, student)
        return self.app.json({"token": token})

    def request_reset(self, request):
        username = self.app.body(request).get("username")
        require(isinstance(username, str) and USERNAME.fullmatch(username), "Проверьте логин ученика.")
        with self.store.connect() as db:
            db.execute(
                """INSERT INTO password_reset_requests (id,student)
                   SELECT ?,id FROM students WHERE username=? AND password IS NOT NULL AND archived=0
                   ON CONFLICT(student) DO NOTHING""",
                (str(uuid.uuid4()), username),
            )
        return self.app.json({})

    def resolve_reset(self, request, reset):
        action = self.app.body(request).get("action")
        require(action in ("approve", "reject"))
        with self.store.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            self.app.teacher(db, request)
            row = db.execute("DELETE FROM password_reset_requests WHERE id=? RETURNING student", (reset,)).fetchone()
            if row is None:
                raise ApiError(404, "Запрос уже обработан.")
            token = self.issue_enrollment(db, row["student"]) if action == "approve" else None
        return self.app.json({"token": token} if token else {})

    def account(self, request, action):
        data = self.app.body(request)
        if action == "logout":
            with self.store.connect() as db:
                db.execute("DELETE FROM student_sessions WHERE token=?", (self.app.session_key(request, STUDENT_COOKIE),))
            return self.app.json({}, headers=[self.app.cookie("", 0, STUDENT_COOKIE)])
        password = data.get("password")
        require(text_field(password, 256), "Введите пароль.")
        previous = self.app.session_key(request, STUDENT_COOKIE)
        token = (self.register(data.get("token"), password, previous) if action == "register"
                 else self.login(data.get("username"), password, previous))
        return self.app.json({}, headers=[self.app.cookie(token, SESSION_AGE, STUDENT_COOKIE)])

    def register(self, token, password, previous):
        require(isinstance(token, str) and TOKEN.fullmatch(token), "Проверьте ссылку для регистрации.")
        require(len(password) >= PASSWORD_MIN_LENGTH,
                f"Пароль должен содержать не менее {PASSWORD_MIN_LENGTH} символов.")
        key = digest(token)
        with self.store.connect() as db:
            row = db.execute("SELECT id FROM students WHERE enrollment=? AND enrollment_until>? AND archived=0",
                             (key, int(time.time()))).fetchone()
        if row is None:
            raise ApiError(410, "Ссылка истекла или уже использована. Попросите преподавателя выдать новую.")
        record = password_record(password)
        with self.store.connect() as db:
            result = db.execute(
                """UPDATE students SET password=?,enrollment=NULL,enrollment_until=NULL
                   WHERE id=? AND enrollment=? AND enrollment_until>?""",
                (record, row["id"], key, int(time.time())),
            )
            if result.rowcount == 0:
                raise ApiError(410, "Ссылка истекла или уже использована. Попросите преподавателя выдать новую.")
            db.execute("DELETE FROM student_sessions WHERE student=?", (row["id"],))
            db.execute("DELETE FROM password_reset_requests WHERE student=?", (row["id"],))
            return student_session(db, row["id"], previous)

    def login(self, username, password, previous):
        require(isinstance(username, str) and USERNAME.fullmatch(username), "Проверьте логин ученика.")
        with self.login_lock, self.store.connect() as db:
            now = time.monotonic()
            self.failures = [(name, when) for name, when in self.failures if now - when < 60]
            if len(self.failures) >= 60 or sum(name == username for name, _ in self.failures) >= 8:
                raise ApiError(429, "Слишком много попыток. Попробуйте через минуту.")
            row = db.execute("SELECT id,password FROM students WHERE username=? AND password IS NOT NULL AND archived=0", (username,)).fetchone()
            match = check_password(password, row["password"] if row else self.empty_password)
            if not row or not match:
                self.failures.append((username, now))
                raise ApiError(401, "Неверный логин или пароль.")
            db.execute("BEGIN IMMEDIATE")
            if not db.execute("SELECT 1 FROM students WHERE id=? AND password=?", (row["id"], row["password"])).fetchone():
                raise ApiError(401, "Войдите с новым паролем.")
            return student_session(db, row["id"], previous)

    def cabinet(self, request, teacher):
        with self.store.connect() as db:
            db.execute("BEGIN")
            if teacher:
                self.app.teacher(db, request)
                student = None
            else:
                student = dict(self.student(db, request))
            data = cabinet_data(db, request.get("QUERY_STRING", ""), student)
            if student is not None:
                data["student"] = student
                data["channels"] = {
                    "sms": self.send_sms is not None, "telegram": self.messengers.telegram is not None,
                    "whatsapp": self.messengers.whatsapp is not None,
                }
            return self.app.json(data)

    def portal(self, request):
        with self.store.connect() as db:
            db.execute("BEGIN")
            student = self.student(db, request)
            boards = db.execute(
                """SELECT b.id,b.title,b.updated FROM boards b JOIN board_students a ON a.board=b.id
                   WHERE a.student=? ORDER BY b.updated DESC,b.id""", (student["id"],),
            ).fetchall()
            homework = db.execute(
                """SELECT h.id,h.board,h.text,h.due,h.completed,h.lesson,l.day,
                          COALESCE(lesson_board.title,b.title) AS title,
                          (SELECT status FROM homework_attempts t WHERE t.homework=h.id AND t.status!='draft'
                           ORDER BY t.submitted DESC,t.rowid DESC LIMIT 1) AS submission_status
                   FROM homework h JOIN board_students a ON a.board=h.board AND a.student=h.student
                   JOIN boards b ON b.id=h.board LEFT JOIN lessons l ON l.id=h.lesson
                   LEFT JOIN boards lesson_board ON lesson_board.id=l.id
                   WHERE h.student=? ORDER BY h.due>=? DESC, ABS(h.due-?)""",
                (student["id"], int(time.time()), int(time.time())),
            ).fetchall()
            homework_items = [{**dict(row), "status": homework_status(row["completed"], row["submission_status"])}
                              for row in homework]
            return self.app.json({
                "student": dict(student), "boards": [dict(row) for row in boards],
                "homework": homework_items, "sms": self.send_sms is not None,
                "channels": {
                    "sms": self.send_sms is not None, "telegram": self.messengers.telegram is not None,
                    "whatsapp": self.messengers.whatsapp is not None,
                },
            })

    def board(self, request, method, board_id, action):
        data = self.app.body(request) if method == "POST" else {}
        evict = None
        family = ()
        with self.store.connect() as db:
            db.execute("BEGIN IMMEDIATE" if method == "POST" else "BEGIN")
            board, actor = self.app.access(db, request, board_id)
            teacher = actor.startswith("teacher:")
            can_read = method == "GET" and (action == "lessons" or
                (action == "homework" and actor.startswith("student:")))
            if not teacher and not can_read:
                raise ApiError(403, "Это действие доступно преподавателю.")
            assigned = self.assigned_student(db, board["root"])
            if action == "lessons":
                response = self.lessons(db, board, method, data)
            elif action == "assignment":
                response, evict = self.assignment(db, {"id": board["root"]}, assigned, method, data)
                if evict is not None:
                    family = self.store.board_family(db, board["root"])
            elif action == "notes":
                response = self.notes(db, board, method, data)
            else:
                response = self.homework(db, board, assigned, teacher, method, data)
        if evict is not None:
            keep_student, guest_digests = evict
            self.app.evict_family(family, evict_students=True, keep_student=keep_student, guest_digests=guest_digests)
        return response

    @staticmethod
    def assigned_student(db, root):
        return db.execute(
            """SELECT s.id,s.name,s.archived FROM board_students a JOIN students s ON s.id=a.student WHERE a.board=?""",
            (root,),
        ).fetchone()

    @staticmethod
    def create_lesson(db, root, invite, title, day):
        require(text_field(title, 100), "Укажите тему занятия.")
        require(isinstance(day, str) and len(day) == 10, "Укажите дату занятия.")
        try:
            require(date.fromisoformat(day).isoformat() == day, "Укажите дату занятия.")
        except ValueError:
            raise ApiError(400, "Укажите дату занятия.") from None
        if not db.execute("SELECT 1 FROM lessons WHERE id=?", (root,)).fetchone():
            db.execute("INSERT INTO lessons VALUES (?,?,?,0)", (root, root, day))
        lesson = str(uuid.uuid4())
        now = int(time.time() * 1000)
        db.execute("INSERT INTO boards VALUES (?,?,?,?)", (lesson, title.strip(), secrets.token_urlsafe(32), now))
        latest = db.execute("SELECT MAX(created) FROM lessons WHERE board=?", (root,)).fetchone()[0]
        db.execute("INSERT INTO lessons VALUES (?,?,?,?)", (lesson, root, day, max(now, latest + 1)))
        db.execute("UPDATE boards SET updated=? WHERE id=?", (now, root))
        return lesson

    def lessons(self, db, board, method, data):
        root = board["root"]
        if method == "GET":
            if board.get("access_scope") == "lesson":
                row = db.execute(
                    "SELECT l.id,l.day,b.title FROM lessons l JOIN boards b ON b.id=l.id WHERE l.id=? AND l.board=?",
                    (board["id"], root),
                ).fetchone()
                return self.app.json({"root": board["id"], "lessons": [dict(row)] if row else []})
            rows = db.execute(
                """SELECT l.id,CASE WHEN l.id!=l.board THEN l.day END AS day,
                          CASE WHEN l.id=l.board THEN 'Предыдущие материалы' ELSE b.title END AS title
                   FROM lessons l JOIN boards b ON b.id=l.id WHERE l.board=? ORDER BY l.created DESC,l.id""",
                (root,),
            ).fetchall()
            return self.app.json({"root": root, "lessons": [dict(row) for row in rows] or
                                  [{"id": root, "title": board["title"], "day": None}]})
        lesson = self.create_lesson(db, root, board["invite"], data.get("title"), data.get("day"))
        return self.app.json({"id": lesson}, 201)

    def schedule_route(self, request, method, path):
        if path == "/api/teacher/schedule" and method in ("GET", "POST"):
            if method == "GET":
                with self.store.connect() as db:
                    db.execute("BEGIN")
                    self.app.teacher(db, request)
                    return self.app.json({"entries": schedule_occurrences(db, include_past_dated=True)})
            with self.store.connect() as db:
                db.execute("BEGIN IMMEDIATE")
                self.app.teacher(db, request)
                return self.app.json(self.save_schedule(db, None, self.app.body(request)), 201)
        match = re.fullmatch(r"/api/teacher/schedule/([^/]+)(?:/(delete|start))?", path)
        if match and is_uuid(match[1]) and method == "POST":
            entry_id, action = match.groups()
            with self.store.connect() as db:
                db.execute("BEGIN IMMEDIATE")
                self.app.teacher(db, request)
                data = self.app.body(request)
                if action == "delete":
                    return self.app.json(self.delete_schedule(db, entry_id))
                if action == "start":
                    payload, created = self.start_schedule(db, entry_id, data)
                    return self.app.json(payload, 201 if created else 200)
                return self.app.json(self.save_schedule(db, entry_id, data))
        with self.store.connect() as db:
            self.app.teacher(db, request)
        raise ApiError(404, "Страница не найдена.")

    @staticmethod
    def save_schedule(db, entry_id, data):
        existing = None
        if entry_id is not None:
            existing = db.execute("SELECT id,student,board FROM schedule_entries WHERE id=?", (entry_id,)).fetchone()
            if existing is None:
                raise ApiError(404, "Занятие в расписании не найдено.")
        student = data.get("student")
        require(
            is_uuid(student) and db.execute("SELECT 1 FROM students WHERE id=? AND archived=0", (student,)).fetchone(),
            "Выберите действующего ученика.",
        )
        board = data.get("board")
        if board is not None:
            require(
                is_uuid(board) and db.execute(
                    """SELECT 1 FROM boards b JOIN board_students a ON a.board=b.id
                       WHERE b.id=? AND a.student=?
                         AND NOT EXISTS (SELECT 1 FROM lessons l WHERE l.id=b.id AND l.board!=b.id)""",
                    (board, student),
                ).fetchone(),
                "Выберите доску, назначенную этому ученику.",
            )
        starts_at = data.get("starts_at")
        weekday = data.get("weekday")
        time_hm = data.get("time")
        if starts_at is not None:
            require(weekday is None and time_hm is None, "Укажите дату и время или день недели и время.")
            require(
                type(starts_at) is int and MIN_SCHEDULE_TIMESTAMP <= starts_at <= MAX_SCHEDULE_TIMESTAMP,
                "Укажите корректную дату и время занятия.",
            )
        else:
            require(type(weekday) is int and 1 <= weekday <= 7, "Укажите день недели от 1 до 7.")
            require(isinstance(time_hm, str) and SCHEDULE_TIME.fullmatch(time_hm) is not None,
                    "Укажите время в формате ЧЧ:ММ.")
        duration = data.get("duration_minutes")
        require(type(duration) is int and 5 <= duration <= 480, "Укажите длительность занятия от 5 до 480 минут.")
        topic = data.get("topic", "")
        note = data.get("note", "")
        require(text_field(topic, 100, allow_empty=True), "Тема занятия может содержать до 100 символов.")
        require(text_field(note, 2000, allow_empty=True), "Заметка может содержать до 2000 символов.")
        topic, note = topic.strip(), note.strip()
        now = int(time.time())
        if entry_id is None:
            entry_id = str(uuid.uuid4())
            db.execute(
                """INSERT INTO schedule_entries
                   (id,student,board,starts_at,weekday,time_hm,duration_minutes,topic,note,created,updated)
                   VALUES (?,?,?,?,?,?,?,?,?,?,?)""",
                (entry_id, student, board, starts_at, weekday, time_hm, duration, topic, note, now, now),
            )
        else:
            db.execute(
                """UPDATE schedule_entries
                   SET student=?,board=?,starts_at=?,weekday=?,time_hm=?,duration_minutes=?,topic=?,note=?,updated=?
                   WHERE id=?""",
                (student, board, starts_at, weekday, time_hm, duration, topic, note, now, entry_id),
            )
            if existing["student"] != student or existing["board"] != board:
                db.execute("DELETE FROM schedule_lessons WHERE entry=?", (entry_id,))
        return schedule_occurrences(db, now=now, conditions=[("id=?", entry_id)], include_past_dated=True)[0]

    @staticmethod
    def delete_schedule(db, entry_id):
        result = db.execute("DELETE FROM schedule_entries WHERE id=?", (entry_id,))
        if result.rowcount == 0:
            raise ApiError(404, "Занятие в расписании не найдено.")
        return {}

    def start_schedule(self, db, entry_id, data):
        entry = db.execute(
            """SELECT e.*,s.name AS student_name,s.archived AS student_archived
               FROM schedule_entries e JOIN students s ON s.id=e.student WHERE e.id=?""",
            (entry_id,),
        ).fetchone()
        if entry is None:
            raise ApiError(404, "Занятие в расписании не найдено.")
        if entry["student_archived"]:
            raise ApiError(409, "Аккаунт ученика удалён. Выберите действующего ученика.")
        occurs_at = data.get("occurs_at")
        require(
            type(occurs_at) is int and MIN_SCHEDULE_TIMESTAMP <= occurs_at <= MAX_SCHEDULE_TIMESTAMP,
            "Укажите дату и время занятия из расписания.",
        )
        occ_dt = datetime.fromtimestamp(occurs_at, MOSCOW_TZ)
        if entry["starts_at"] is not None:
            require(occurs_at == entry["starts_at"], "Указанное время не совпадает с расписанием.")
        else:
            require(
                occ_dt.isoweekday() == entry["weekday"]
                and occ_dt.strftime("%H:%M") == entry["time_hm"]
                and occ_dt.second == 0,
                "Указанное время не совпадает с расписанием.",
            )
        existing = db.execute(
            """SELECT sl.lesson,l.board AS root
               FROM schedule_lessons sl JOIN lessons l ON l.id=sl.lesson
               WHERE sl.entry=? AND sl.occurs_at=?""",
            (entry_id, occurs_at),
        ).fetchone()
        if existing is not None:
            if not db.execute("SELECT 1 FROM board_students WHERE board=? AND student=?",
                              (existing["root"], entry["student"])).fetchone():
                raise ApiError(409, "Доска больше не назначена этому ученику. Выберите другую доску в расписании.")
            return {"id": existing["lesson"]}, False
        if entry["board"] is not None:
            root = db.execute(
                """SELECT b.id,b.title,b.invite FROM boards b JOIN board_students a ON a.board=b.id
                   WHERE b.id=? AND a.student=?
                     AND NOT EXISTS (SELECT 1 FROM lessons l WHERE l.id=b.id AND l.board!=b.id)""",
                (entry["board"], entry["student"]),
            ).fetchone()
            if root is None:
                raise ApiError(409, "Доска больше не назначена этому ученику. Выберите другую доску в расписании.")
        else:
            root = db.execute(
                """SELECT b.id,b.title,b.invite FROM boards b JOIN board_students a ON a.board=b.id
                   WHERE a.student=?
                     AND NOT EXISTS (SELECT 1 FROM lessons l WHERE l.id=b.id AND l.board!=b.id)
                   ORDER BY b.updated DESC,b.id LIMIT 1""",
                (entry["student"],),
            ).fetchone()
            if root is None:
                root_id = str(uuid.uuid4())
                invite = secrets.token_urlsafe(32)
                now_ms = int(time.time() * 1000)
                board_title = entry["student_name"].strip()[:100] or "Доска"
                db.execute("INSERT INTO boards VALUES (?,?,?,?)", (root_id, board_title, invite, now_ms))
                db.execute("INSERT INTO board_students VALUES (?,?)", (root_id, entry["student"]))
                root = {"id": root_id, "title": board_title, "invite": invite}
        day = occ_dt.strftime("%Y-%m-%d")
        title = entry["topic"].strip() or f"Урок {occ_dt.strftime('%d.%m.%Y')}"
        lesson_id = self.create_lesson(db, root["id"], root["invite"], title, day)
        db.execute("INSERT INTO schedule_lessons (entry,occurs_at,lesson) VALUES (?,?,?)",
                   (entry_id, occurs_at, lesson_id))
        return {"id": lesson_id}, True

    def assignment(self, db, board, assigned, method, data):
        if method == "GET":
            students = db.execute("SELECT id,name,username FROM students WHERE archived=0 ORDER BY name,id").fetchall()
            return self.app.json({
                "student": dict(assigned) if assigned else None,
                "students": [dict(row) for row in students],
                "activeLinkCount": self.store.count_guest_links(db, board["id"]),
            }), None
        revoke_guest_links = data.get("revokeGuestLinks", False)
        require(type(revoke_guest_links) is bool)
        student = data.get("student")
        if student is None and "student" in data:
            db.execute("DELETE FROM board_students WHERE board=?", (board["id"],))
            keep = None
        else:
            require(is_uuid(student) and db.execute("SELECT 1 FROM students WHERE id=? AND archived=0", (student,)).fetchone(),
                    "Выберите ученика из списка.")
            db.execute(
                "INSERT INTO board_students VALUES (?,?) ON CONFLICT(board) DO UPDATE SET student=excluded.student",
                (board["id"], student),
            )
            keep = student
        previous = assigned["id"] if assigned else None
        new_invite = None
        guest_digests = []
        if revoke_guest_links and keep != previous:
            new_invite, guest_digests = self.store.revoke_all_guest_links(db, board["id"])
        result = {"revokedGuestLinks": bool(guest_digests)}
        if new_invite is not None:
            result["invite"] = new_invite
        return self.app.json(result), (keep, guest_digests)

    def notes(self, db, board, method, data):
        row = db.execute("SELECT text,revision FROM board_notes WHERE board=?", (board["id"],)).fetchone()
        if method == "GET":
            return self.app.json(dict(row) if row else {"text": "", "revision": None})
        text = data.get("text")
        require(text_field(text, 12000, allow_empty=True), "Заметка может содержать до 12 000 символов.")
        if row and row["text"] == text:
            return self.app.json(dict(row))
        if data.get("revision") != (row["revision"] if row else None):
            raise ApiError(409, "Заметка изменилась в другой вкладке. Скопируйте свой текст и откройте заметку снова.")
        revision = str(uuid.uuid4())
        db.execute(
            "INSERT INTO board_notes VALUES (?,?,?) ON CONFLICT(board) DO UPDATE SET text=excluded.text,revision=excluded.revision",
            (board["id"], text, revision),
        )
        return self.app.json({"text": text, "revision": revision})

    def homework(self, db, board, assigned, teacher, method, data, material=None):
        root, current = board["root"], board["id"]
        lesson = current if db.execute("SELECT 1 FROM lessons WHERE id=?", (current,)).fetchone() else None
        scope = "board=? AND student=? AND (lesson IS ? OR (lesson IS NULL AND board=?))"
        params = (root, assigned["id"], lesson, current) if assigned else None
        if method == "GET":
            tasks = []
            if assigned:
                rows = db.execute(
                    f"""SELECT id,text,due,reminder,completed,
                        (SELECT name FROM homework_files f WHERE f.homework=homework.id AND f.attempt IS NULL
                         ORDER BY f.rowid LIMIT 1) AS material_name,
                        (SELECT status FROM homework_attempts t WHERE t.homework=homework.id AND t.status!='draft'
                         ORDER BY t.submitted DESC,t.rowid DESC LIMIT 1) AS submission_status
                        FROM homework WHERE {scope} ORDER BY due DESC,id""",
                    params,
                )
                tasks = [{**dict(row), "status": homework_status(row["completed"], row["submission_status"])}
                         for row in rows]
                if not teacher:
                    for task in tasks:
                        del task["reminder"]
            return self.app.json({"homework": tasks,
                                  "student": ({"id": assigned["id"], "name": assigned["name"]}
                                              if teacher and assigned and not assigned["archived"] else None)})
        if not assigned:
            raise ApiError(409, "Сначала назначьте ученика на доску.")
        require(data.get("student") == assigned["id"], "Ученик на доске изменился. Откройте домашнее задание снова.")
        text, due, task = data.get("text", ""), data.get("due"), data.get("id")
        action = data.get("action")
        if action in ("delete", "complete", "reopen"):
            require(is_uuid(task))
            if action == "delete":
                result = db.execute(f"DELETE FROM homework WHERE id=? AND {scope}", (task, *params))
                if result.rowcount == 0:
                    raise ApiError(404, "Домашнее задание не найдено.")
            else:
                if assigned["archived"]:
                    raise ApiError(409, "Аккаунт ученика удалён. Выберите действующего ученика.")
                existing = db.execute(f"SELECT id,completed FROM homework WHERE id=? AND {scope}",
                                      (task, *params)).fetchone()
                if existing is None:
                    raise ApiError(404, "Домашнее задание не найдено.")
                latest = self.files.latest_attempt(db, task)
                if latest is not None and latest["status"] == "submitted":
                    raise ApiError(409, "Сначала проверьте сданную работу.")
                if action == "complete":
                    self.files.apply_status(db, task, latest, "accepted", "", None)
                elif latest is None:
                    self.files.apply_status(db, task, None, "assigned", "", None)
                elif existing["completed"] or latest["status"] == "accepted":
                    self.files.apply_status(db, task, latest, "submitted", "", None)
            return self.app.json({"id": task})
        require(text_field(text, 4000, allow_empty=True), "Описание может содержать до 4000 символов.")
        text = text.strip()
        require(type(due) is int and int(time.time()) < due <= 253402300799, "Укажите будущий срок сдачи.")
        create = data.get("create", task is None)
        require(type(create) is bool and (task is None or is_uuid(task)))
        has_material = not text and task is not None and db.execute(
            """SELECT 1 FROM homework_files f JOIN homework h ON h.id=f.homework
               WHERE h.id=? AND h.board=? AND h.student=? AND f.attempt IS NULL""",
            (task, root, assigned["id"]),
        ).fetchone()
        require(text or material is not None or has_material, "Добавьте описание или прикрепите файл.")
        if create:
            if assigned["archived"]:
                raise ApiError(409, "Аккаунт ученика удалён. Выберите действующего ученика.")
            task = task or str(uuid.uuid4())
            inserted = db.execute(
                "INSERT INTO homework (id,board,student,text,due,lesson) VALUES (?,?,?,?,?,?) ON CONFLICT(id) DO NOTHING",
                (task, root, assigned["id"], text, due, lesson),
            )
            if inserted.rowcount == 0:
                same = db.execute(
                    f"SELECT 1 FROM homework WHERE id=? AND {scope} AND text=? AND due=?",
                    (task, *params, text, due),
                ).fetchone()
                if not same:
                    raise ApiError(409, "Задание уже сохранено. Откройте список заданий снова.")
        else:
            require(task is not None)
            update = db.execute(
                f"""UPDATE homework
                   SET text=?, due=?,
                       reminder=CASE WHEN due!=? THEN 'pending' ELSE reminder END,
                       claim_at=CASE WHEN due!=? THEN NULL ELSE claim_at END,
                       revision=revision+1
                   WHERE id=? AND {scope}""",
                (text, due, due, due, task, *params),
            )
            if update.rowcount == 0:
                raise ApiError(404, "Домашнее задание не найдено.")
        if material is not None:
            attachment, uploaded = material
            row = db.execute("SELECT id,completed FROM homework WHERE id=?", (task,)).fetchone()
            self.files.attach(db, row, attachment, None, uploaded)
        return self.app.json({"id": task})

    def notifications(self, request):
        channel = self.app.body(request).get("channel")
        require(channel in ("off", "telegram", "whatsapp", "sms"))
        with self.store.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            student = self.student(db, request)
            db.execute("DELETE FROM telegram_enrollment WHERE student=?", (student["id"],))
            db.execute("DELETE FROM phone_challenges WHERE student=?", (student["id"],))
            if channel == "telegram":
                provider = self.messengers.telegram
                if provider is None:
                    raise ApiError(503, "Telegram пока не настроен.")
                if not student["telegram_linked"]:
                    token = secrets.token_urlsafe(32)
                    db.execute("INSERT INTO telegram_enrollment VALUES (?,?,?)",
                               (student["id"], digest(token), int(time.time()) + 900))
                    return self.app.json({"link": provider.link(token)})
            elif (channel == "whatsapp" and not student["whatsapp_phone"]) or (channel == "sms" and not student["phone"]):
                return self.app.json({"verification": True})
            db.execute("UPDATE students SET reminder_channel=? WHERE id=?", (channel, student["id"]))
        return self.app.json({})

    def phone(self, request, action):
        data = self.app.body(request)
        if action == "start":
            return self.start_phone(request, data.get("phone"), data.get("channel", "sms"))
        with self.store.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            student = self.student(db, request)
            if action == "remove":
                db.execute("UPDATE students SET phone=NULL,reminder_channel=CASE WHEN reminder_channel='sms' THEN 'off' ELSE reminder_channel END WHERE id=?", (student["id"],))
                db.execute("DELETE FROM phone_challenges WHERE student=?", (student["id"],))
                return self.app.json({})
            code = data.get("code")
            require(isinstance(code, str) and CODE.fullmatch(code), "Введите шесть цифр из SMS.")
            row = db.execute("SELECT * FROM phone_challenges WHERE student=? AND expires>? AND attempts>0",
                             (student["id"], int(time.time()))).fetchone()
            if row is None:
                raise ApiError(410, "Код истёк или больше не действует. Запросите новый.")
            if check_password(code, row["secret"]):
                field = "whatsapp_phone" if row["channel"] == "whatsapp" else "phone"
                db.execute(f"UPDATE students SET {field}=?,reminder_channel=? WHERE id=?",
                           (row["phone"], row["channel"], student["id"]))
                db.execute("DELETE FROM phone_challenges WHERE student=?", (student["id"],))
                return self.app.json({"phone": row["phone"]})
            db.execute("UPDATE phone_challenges SET attempts=attempts-1 WHERE student=?", (student["id"],))
        raise ApiError(400, "Код не подошёл." if row["attempts"] > 1 else "Попытки исчерпаны. Запросите новый код.")

    def start_phone(self, request, phone, channel):
        require(channel in ("sms", "whatsapp"))
        whatsapp = self.messengers.whatsapp
        if (channel == "sms" and self.send_sms is None) or (channel == "whatsapp" and whatsapp is None):
            raise ApiError(503, "Отправка кода пока не настроена.")
        require(isinstance(phone, str) and len(phone) <= 35, "Укажите номер с кодом страны.")
        phone = re.sub(r"[\s()-]", "", phone)
        require(PHONE.fullmatch(phone), "Укажите номер с кодом страны, например +79991234567.")
        code = f"{secrets.randbelow(1_000_000):06}"
        now = int(time.time())
        with self.store.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            student = self.student(db, request)["id"]
            phone_hash = digest(phone)
            db.execute("DELETE FROM sms_requests WHERE sent_at<=?", (now - 3600,))
            count, attempts, last = db.execute(
                """SELECT count(*),sum(student=? OR phone_hash=?),
                   max(CASE WHEN student=? OR phone_hash=? THEN sent_at END) FROM sms_requests""",
                (student, phone_hash, student, phone_hash),
            ).fetchone()
            if count >= 60 or (attempts or 0) >= 5 or (last is not None and now - last < 60):
                raise ApiError(429, "Слишком много запросов. Попробуйте позже.")
            secret = password_record(code)
            db.execute("INSERT INTO sms_requests VALUES (?,?,?)", (student, phone_hash, now))
            db.execute(
                """INSERT INTO phone_challenges VALUES (?,?,?,?,5,?) ON CONFLICT(student) DO UPDATE SET
                   phone=excluded.phone,secret=excluded.secret,expires=excluded.expires,
                   attempts=excluded.attempts,channel=excluded.channel""",
                (student, phone, secret, now + CODE_AGE, channel),
            )
        try:
            if channel == "whatsapp":
                whatsapp.verify(phone, code)
            else:
                self.send_sms(phone, f"Код подтверждения номера для онлайн-доски: {code}")
        except SmsError as error:
            if not error.uncertain:
                with self.store.connect() as db:
                    db.execute("DELETE FROM phone_challenges WHERE student=? AND secret=?", (student, secret))
                raise ApiError(502, "Не удалось отправить код. Попробуйте позже.") from None
        return self.app.json({"expiresIn": CODE_AGE})
