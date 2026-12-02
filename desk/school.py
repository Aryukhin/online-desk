import re
import secrets
import threading
import time
import uuid

from .protocol import TOKEN, ApiError, is_uuid, require, text_field
from .sms import SmsError
from .store import SESSION_AGE, check_password, digest, password_record


STUDENT_COOKIE = "desk_student"
USERNAME = re.compile(r"[a-z0-9][a-z0-9._-]{2,39}")
PHONE = re.compile(r"\+[1-9][0-9]{7,14}")
CODE = re.compile(r"[0-9]{6}")
ENROLLMENT_AGE = 3 * 86400
CODE_AGE = 10 * 60


def student_session(db, student):
    token = secrets.token_urlsafe(32)
    now = int(time.time())
    db.execute("DELETE FROM student_sessions WHERE expires<=?", (now,))
    db.execute("INSERT INTO student_sessions VALUES (?,?,?)", (digest(token), student, now + SESSION_AGE))
    return token


class School:
    def __init__(self, app, send_sms):
        self.app = app
        self.store = app.store
        self.send_sms = send_sms
        self.login_lock = threading.Lock()
        self.failures = []
        self.empty_password = password_record(secrets.token_urlsafe(24))

    def student(self, db, request):
        row = db.execute(
            """SELECT s.id,s.name,s.username,s.phone FROM student_sessions a JOIN students s ON s.id=a.student
               WHERE a.token=? AND a.expires>?""",
            (self.app.session_key(request, STUDENT_COOKIE), int(time.time())),
        ).fetchone()
        if row is None:
            raise ApiError(401, "Войдите как ученик.")
        return row

    def route(self, request, method, path):
        if path == "/api/students" and method in ("GET", "POST"):
            return self.roster(request, method)
        if path in ("/api/student/login", "/api/student/register", "/api/student/logout") and method == "POST":
            return self.account(request, path.rsplit("/", 1)[1])
        if path == "/api/student" and method == "GET":
            return self.portal(request)
        if path in ("/api/student/phone/start", "/api/student/phone/confirm", "/api/student/phone/remove") and method == "POST":
            return self.phone(request, path.rsplit("/", 1)[1])
        match = re.fullmatch(r"/api/students/([^/]+)/enrollment", path)
        if match and is_uuid(match[1]) and method == "POST":
            return self.enrollment(request, match[1])
        raise ApiError(404, "Страница не найдена.")

    def roster(self, request, method):
        if method == "GET":
            with self.store.connect() as db:
                self.app.teacher(db, request)
                rows = db.execute(
                    "SELECT id,name,username,password IS NOT NULL AS active FROM students ORDER BY name,id"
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

    def enrollment(self, request, student):
        self.app.body(request)
        token = secrets.token_urlsafe(32)
        with self.store.connect() as db:
            self.app.teacher(db, request)
            update = db.execute("UPDATE students SET enrollment=?,enrollment_until=? WHERE id=?",
                                (digest(token), int(time.time()) + ENROLLMENT_AGE, student))
            if update.rowcount == 0:
                raise ApiError(404, "Ученик не найден.")
        return self.app.json({"token": token})

    def account(self, request, action):
        data = self.app.body(request)
        if action == "logout":
            with self.store.connect() as db:
                db.execute("DELETE FROM student_sessions WHERE token=?", (self.app.session_key(request, STUDENT_COOKIE),))
            return self.app.json({}, headers=[self.app.cookie("", 0, STUDENT_COOKIE)])
        password = data.get("password")
        require(text_field(password, 256), "Введите пароль.")
        token = self.register(data.get("token"), password) if action == "register" else self.login(data.get("username"), password)
        return self.app.json({}, headers=[self.app.cookie(token, SESSION_AGE, STUDENT_COOKIE)])

    def register(self, token, password):
        require(isinstance(token, str) and TOKEN.fullmatch(token), "Проверьте ссылку для регистрации.")
        require(len(password) >= 12, "Пароль должен содержать не менее 12 символов.")
        key = digest(token)
        with self.store.connect() as db:
            row = db.execute("SELECT id FROM students WHERE enrollment=? AND enrollment_until>?",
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
            return student_session(db, row["id"])

    def login(self, username, password):
        require(isinstance(username, str) and USERNAME.fullmatch(username), "Проверьте логин ученика.")
        with self.login_lock, self.store.connect() as db:
            now = time.monotonic()
            self.failures = [(name, when) for name, when in self.failures if now - when < 60]
            if len(self.failures) >= 60 or sum(name == username for name, _ in self.failures) >= 8:
                raise ApiError(429, "Слишком много попыток. Попробуйте через минуту.")
            row = db.execute("SELECT id,password FROM students WHERE username=? AND password IS NOT NULL", (username,)).fetchone()
            match = check_password(password, row["password"] if row else self.empty_password)
            if not row or not match:
                self.failures.append((username, now))
                raise ApiError(401, "Неверный логин или пароль.")
            db.execute("BEGIN IMMEDIATE")
            if not db.execute("SELECT 1 FROM students WHERE id=? AND password=?", (row["id"], row["password"])).fetchone():
                raise ApiError(401, "Войдите с новым паролем.")
            return student_session(db, row["id"])

    def portal(self, request):
        with self.store.connect() as db:
            db.execute("BEGIN")
            student = self.student(db, request)
            boards = db.execute(
                """SELECT b.id,b.title,b.updated FROM boards b JOIN board_students a ON a.board=b.id
                   WHERE a.student=? ORDER BY b.updated DESC,b.id""", (student["id"],),
            ).fetchall()
            homework = db.execute(
                """SELECT h.id,h.board,h.text,h.due,b.title FROM homework h
                   JOIN board_students a ON a.board=h.board AND a.student=h.student JOIN boards b ON b.id=h.board
                   WHERE h.student=? ORDER BY h.due>=? DESC, ABS(h.due-?)""",
                (student["id"], int(time.time()), int(time.time())),
            ).fetchall()
            return self.app.json({
                "student": dict(student), "boards": [dict(row) for row in boards],
                "homework": [dict(row) for row in homework], "sms": self.send_sms is not None,
            })

    def board(self, request, method, board_id, action):
        data = self.app.body(request) if method == "POST" else {}
        evict = None
        with self.store.connect() as db:
            db.execute("BEGIN IMMEDIATE" if method == "POST" else "BEGIN")
            board, actor = self.app.access(db, request, board_id)
            teacher = actor.startswith("teacher:")
            if not teacher and (action != "homework" or method != "GET" or not actor.startswith("student:")):
                raise ApiError(403, "Это действие доступно преподавателю.")
            assigned = db.execute(
                """SELECT s.id,s.name FROM board_students a JOIN students s ON s.id=a.student WHERE a.board=?""",
                (board_id,),
            ).fetchone()
            if action == "assignment":
                response, evict = self.assignment(db, board, assigned, method, data)
            elif action == "notes":
                response = self.notes(db, board, method, data)
            else:
                response = self.homework(db, board, assigned, teacher, method, data)
        if evict is not None:
            self.app.evict_students(board_id, evict[0])
        return response

    def assignment(self, db, board, assigned, method, data):
        if method == "GET":
            students = db.execute("SELECT id,name,username FROM students ORDER BY name,id").fetchall()
            return self.app.json({"student": dict(assigned) if assigned else None, "students": [dict(row) for row in students]}), None
        student = data.get("student")
        if student is None and "student" in data:
            db.execute("DELETE FROM board_students WHERE board=?", (board["id"],))
            keep = None
        else:
            require(is_uuid(student) and db.execute("SELECT 1 FROM students WHERE id=?", (student,)).fetchone(),
                    "Выберите ученика из списка.")
            db.execute(
                "INSERT INTO board_students VALUES (?,?) ON CONFLICT(board) DO UPDATE SET student=excluded.student",
                (board["id"], student),
            )
            keep = student
        return self.app.json({}), (keep,)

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

    def homework(self, db, board, assigned, teacher, method, data):
        if method == "GET":
            tasks = []
            if assigned:
                rows = db.execute(
                    "SELECT id,text,due,reminder FROM homework WHERE board=? AND student=? ORDER BY due DESC,id",
                    (board["id"], assigned["id"]),
                )
                tasks = [dict(row) for row in rows]
                if not teacher:
                    for task in tasks:
                        del task["reminder"]
            return self.app.json({"homework": tasks, "student": dict(assigned) if teacher and assigned else None})
        if not assigned:
            raise ApiError(409, "Сначала назначьте ученика на доску.")
        require(data.get("student") == assigned["id"], "Ученик на доске изменился. Откройте домашнее задание снова.")
        text, due, task = data.get("text"), data.get("due"), data.get("id")
        require(text_field(text, 4000), "Укажите задание длиной до 4000 символов.")
        require(type(due) is int and int(time.time()) < due <= 253402300799, "Укажите будущий срок сдачи.")
        create = data.get("create", task is None)
        require(type(create) is bool and (task is None or is_uuid(task)))
        if create:
            task = task or str(uuid.uuid4())
            inserted = db.execute(
                "INSERT INTO homework (id,board,student,text,due) VALUES (?,?,?,?,?) ON CONFLICT(id) DO NOTHING",
                (task, board["id"], assigned["id"], text.strip(), due),
            )
            if inserted.rowcount == 0:
                same = db.execute(
                    "SELECT 1 FROM homework WHERE id=? AND board=? AND student=? AND text=? AND due=?",
                    (task, board["id"], assigned["id"], text.strip(), due),
                ).fetchone()
                if not same:
                    raise ApiError(409, "Задание уже сохранено. Откройте список заданий снова.")
        else:
            require(task is not None)
            update = db.execute(
                """UPDATE homework
                   SET text=?, due=?,
                       reminder=CASE WHEN due!=? THEN 'pending' ELSE reminder END,
                       claim_at=CASE WHEN due!=? THEN NULL ELSE claim_at END
                   WHERE id=? AND board=? AND student=?""",
                (text.strip(), due, due, due, task, board["id"], assigned["id"]),
            )
            if update.rowcount == 0:
                raise ApiError(404, "Домашнее задание не найдено.")
        return self.app.json({"id": task})

    def phone(self, request, action):
        data = self.app.body(request)
        if action == "start":
            return self.start_phone(request, data.get("phone"))
        with self.store.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            student = self.student(db, request)
            if action == "remove":
                db.execute("UPDATE students SET phone=NULL WHERE id=?", (student["id"],))
                db.execute("DELETE FROM phone_challenges WHERE student=?", (student["id"],))
                return self.app.json({})
            code = data.get("code")
            require(isinstance(code, str) and CODE.fullmatch(code), "Введите шесть цифр из SMS.")
            row = db.execute("SELECT * FROM phone_challenges WHERE student=? AND expires>? AND attempts>0",
                             (student["id"], int(time.time()))).fetchone()
            if row is None:
                raise ApiError(410, "Код истёк или больше не действует. Запросите новый.")
            if check_password(code, row["secret"]):
                db.execute("UPDATE students SET phone=? WHERE id=?", (row["phone"], student["id"]))
                db.execute("DELETE FROM phone_challenges WHERE student=?", (student["id"],))
                return self.app.json({"phone": row["phone"]})
            db.execute("UPDATE phone_challenges SET attempts=attempts-1 WHERE student=?", (student["id"],))
        raise ApiError(400, "Код не подошёл." if row["attempts"] > 1 else "Попытки исчерпаны. Запросите новый код.")

    def start_phone(self, request, phone):
        require(isinstance(phone, str) and len(phone) <= 35, "Укажите номер с кодом страны.")
        phone = re.sub(r"[\s()-]", "", phone)
        require(PHONE.fullmatch(phone), "Укажите номер с кодом страны, например +79991234567.")
        code = f"{secrets.randbelow(1_000_000):06}"
        now = int(time.time())
        with self.store.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            student = self.student(db, request)["id"]
            if self.send_sms is None:
                raise ApiError(503, "Отправка SMS пока не настроена.")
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
                """INSERT INTO phone_challenges VALUES (?,?,?,?,5) ON CONFLICT(student) DO UPDATE SET
                   phone=excluded.phone,secret=excluded.secret,expires=excluded.expires,attempts=excluded.attempts""",
                (student, phone, secret, now + CODE_AGE),
            )
        try:
            self.send_sms(phone, f"Код подтверждения номера для онлайн-доски: {code}")
        except SmsError as error:
            if not error.uncertain:
                with self.store.connect() as db:
                    db.execute("DELETE FROM phone_challenges WHERE student=? AND secret=?", (student, secret))
                raise ApiError(502, "Не удалось отправить SMS. Попробуйте позже.") from None
        return self.app.json({"expiresIn": CODE_AGE})
