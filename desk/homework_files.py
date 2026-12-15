"""Private homework attachments and submission attempts."""
import hashlib
import shutil
import sqlite3
import tempfile
import time
from contextlib import ExitStack
from errno import ENOSPC
from pathlib import PurePath
from urllib.parse import quote, unquote
from zipfile import BadZipFile, ZipFile

from .protocol import ApiError, is_uuid, require, text_field

CHUNK = 64 * 1024
MAX_FILE = 10 * 1024 * 1024
MAX_FILES = 5
MAX_TOTAL = 256 * 1024 * 1024
DISK_RESERVE = 128 * 1024 * 1024
DRAFT_AGE = 7 * 86400
MIMES = {
    ".pdf": "application/pdf", ".png": "image/png", ".jpg": "image/jpeg", ".jpeg": "image/jpeg",
    ".docx": "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
}


def file_type(name, stream, size):
    suffix = PurePath(name).suffix.lower()
    head = stream.read(32)
    if suffix == ".pdf" and head.startswith(b"%PDF-"):
        stream.seek(max(0, size - 1024))
        if stream.read().rstrip().endswith(b"%%EOF"):
            return MIMES[suffix]
    if suffix == ".png" and head.startswith(b"\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR"):
        stream.seek(-12, 2)
        if stream.read() == b"\x00\x00\x00\x00IEND\xaeB\x60\x82":
            return MIMES[suffix]
    if suffix in (".jpg", ".jpeg") and head.startswith(b"\xff\xd8\xff"):
        stream.seek(-2, 2)
        if stream.read() == b"\xff\xd9":
            return MIMES[suffix]
    if suffix == ".docx" and head.startswith(b"PK\x03\x04"):
        try:
            with ZipFile(stream) as archive:
                entries = archive.infolist()
                names = {entry.filename for entry in entries}
                parts = {"[Content_Types].xml", "_rels/.rels", "word/document.xml"}
                if (0 < len(entries) <= 1000 and len(entries) == len(names) and parts <= names
                        and sum(entry.file_size for entry in entries) <= 50 * 1024 * 1024
                        and all(not (entry.flag_bits & 1) for entry in entries)
                        and archive.getinfo("[Content_Types].xml").file_size <= CHUNK):
                    with archive.open("[Content_Types].xml") as types:
                        if b"wordprocessingml.document.main+xml" in types.read(CHUNK):
                            return MIMES[suffix]
        except (BadZipFile, EOFError, OSError, RuntimeError, ValueError):
            pass
    raise ApiError(415, "Содержимое файла не соответствует формату PDF, PNG, JPEG или DOCX.")


class FileDownload:
    def __init__(self, stack, blob, size):
        self.stack, self.blob, self.size = stack, blob, size

    def __len__(self):
        return self.size

    def __iter__(self):
        try:
            while chunk := self.blob.read(CHUNK):
                yield chunk
        finally:
            self.close()

    def close(self):
        self.stack.close()


class HomeworkFiles:
    def __init__(self, school):
        self.school = school
        self.store = school.store
        self.app = school.app

    def task(self, db, request, teacher, task, editing=False):
        student = None
        if teacher:
            self.app.teacher(db, request)
        else:
            student = self.school.student(db, request)["id"]
        row = db.execute(
            """SELECT h.*, COALESCE(a.student=h.student,0) AND s.archived=0 AS active
               FROM homework h JOIN students s ON s.id=h.student
               LEFT JOIN board_students a ON a.board=h.board WHERE h.id=?""", (task,),
        ).fetchone()
        if row is None or (not teacher and (row["student"] != student or not row["active"])):
            raise ApiError(404, "Домашнее задание недоступно.")
        if editing and not row["active"]:
            raise ApiError(409, "Назначение ученика изменилось.")
        return row

    def route(self, request, method, teacher, task, attachment):
        action = request.get("QUERY_STRING", "")
        if method == "GET" and attachment:
            return self.download(request, teacher, task, attachment)
        if method == "GET" and not attachment:
            with self.store.connect() as db:
                db.execute("BEGIN")
                row = self.task(db, request, teacher, task)
                return self.app.json(self.metadata(db, row, teacher))
        if method == "POST" and attachment and action == "upload":
            return self.upload(request, teacher, task, attachment)
        if method == "POST" and attachment and action == "remove":
            return self.remove(request, teacher, task, attachment)
        if method == "POST" and not attachment and action in ("submit", "review"):
            return self.transition(request, teacher, task, action)
        raise ApiError(404, "Страница не найдена.")

    def metadata(self, db, row, teacher):
        task = row["id"]
        attempts = {item["id"]: {**dict(item), "files": []} for item in db.execute(
            """SELECT id,submitted,comment,review,status FROM homework_attempts
               WHERE homework=? AND (?=0 OR status!='draft') ORDER BY submitted,rowid""", (task, int(teacher)),
        )}
        materials = []
        for item in db.execute("""SELECT id,name,size,attempt FROM homework_files
                                  WHERE homework=? ORDER BY rowid""", (task,)):
            meta = {key: item[key] for key in ("id", "name", "size")}
            if item["attempt"] is None:
                materials.append(meta)
            elif item["attempt"] in attempts:
                attempts[item["attempt"]]["files"].append(meta)
        return {"files": materials, "attempts": list(attempts.values()), "completed": bool(row["completed"]),
                "editable": bool(row["active"])}

    def download(self, request, teacher, task, attachment):
        with ExitStack() as stack:
            db = stack.enter_context(self.store.connect())
            db.execute("BEGIN")
            self.task(db, request, teacher, task)
            row = db.execute(
                """SELECT f.rowid,f.name,f.mime,f.size FROM homework_files f
                   LEFT JOIN homework_attempts a ON a.id=f.attempt
                   WHERE f.id=? AND f.homework=? AND (?=0 OR a.status IS NOT 'draft')""",
                (attachment, task, int(teacher)),
            ).fetchone()
            if row is None:
                raise ApiError(404, "Файл не найден.")
            blob = stack.enter_context(db.blobopen("homework_files", "data", row["rowid"], readonly=True))
            headers = [("Content-Type", row["mime"]), ("Cache-Control", "no-store"),
                       ("Content-Disposition", "attachment; filename*=UTF-8''" + quote(row["name"], safe=""))]
            return 200, headers, FileDownload(stack.pop_all(), blob, row["size"])

    def open_draft(self, db, task, attempt, now):
        row = db.execute("SELECT homework,status FROM homework_attempts WHERE id=?", (attempt,)).fetchone()
        if row:
            if row["homework"] != task or row["status"] != "draft":
                raise ApiError(409, "Эта попытка уже отправлена.")
            db.execute("UPDATE homework_attempts SET updated=? WHERE id=?", (now, attempt))
        else:
            if db.execute("SELECT 1 FROM homework_attempts WHERE homework=? AND status='draft'", (task,)).fetchone():
                raise ApiError(409, "Уже открыт черновик. Загрузите список файлов заново.")
            db.execute("INSERT INTO homework_attempts (id,homework,updated) VALUES (?,?,?)", (attempt, task, now))

    def upload(self, request, teacher, task, attachment):
        try:
            name = unquote(request.get("HTTP_X_DESK_FILE_NAME", ""), errors="strict").strip()
        except UnicodeError:
            raise ApiError(400, "Имя файла содержит недопустимые символы.") from None
        require(text_field(name, 200) and not any(ord(ch) < 32 or ch in "/\\" for ch in name)
                and PurePath(name).suffix.lower() in MIMES, "Выберите PDF, PNG, JPEG или DOCX.")
        size = request.get("CONTENT_LENGTH", "")
        require(size.isascii() and size.isdecimal() and len(size) < 9 and int(size) > 0, "Файл пуст или обрезан.")
        size = int(size)
        if size > MAX_FILE:
            raise ApiError(413, "Файл превышает 10 МиБ.")
        attempt = request.get("HTTP_X_DESK_ATTEMPT")
        require((attempt is None) if teacher else is_uuid(attempt))
        with self.store.connect() as db:
            self.task(db, request, teacher, task, editing=True)

        if shutil.disk_usage(self.store.path.parent).free < DISK_RESERVE + 4 * size:
            raise ApiError(507, "На сервере недостаточно места для загрузки.")
        try:
            with tempfile.TemporaryFile(dir=self.store.path.parent) as content:
                digest = hashlib.sha256()
                remaining = size
                while remaining:
                    chunk = request["wsgi.input"].read(min(remaining, CHUNK))
                    require(chunk, "Не удалось получить файл целиком.")
                    remaining -= len(chunk)
                    digest.update(chunk)
                    content.write(chunk)
                content.seek(0)
                mime = file_type(name, content, size)
                content.seek(0)
                return self.save_file(request, teacher, task, attachment, attempt, name, mime, size,
                                      digest.hexdigest(), content)
        except (OSError, sqlite3.OperationalError) as error:
            if getattr(error, "sqlite_errorcode", None) == sqlite3.SQLITE_FULL or getattr(error, "errno", None) == ENOSPC:
                raise ApiError(507, "На сервере недостаточно места для загрузки.") from error
            raise

    def save_file(self, request, teacher, task, attachment, attempt, name, mime, size, digest, content):
        with self.store.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            row = self.task(db, request, teacher, task, editing=True)
            old = db.execute("SELECT id,homework,attempt,name,checksum,size FROM homework_files WHERE id=?",
                             (attachment,)).fetchone()
            if old:
                if (old["homework"], old["attempt"], old["name"], old["checksum"]) == (task, attempt, name, digest):
                    return self.app.json({key: old[key] for key in ("id", "name", "size")})
                raise ApiError(409, "Идентификатор загрузки уже используется.")
            now = int(time.time())
            db.execute("DELETE FROM homework_attempts WHERE status='draft' AND updated<?", (now - DRAFT_AGE,))
            if not teacher:
                self.can_submit(db, row)
                self.open_draft(db, task, attempt, now)
            count = db.execute("SELECT count(*) FROM homework_files WHERE homework=? AND attempt IS ?",
                               (task, attempt)).fetchone()[0]
            if count >= MAX_FILES:
                raise ApiError(409, "Прикрепите до пяти файлов.")
            if db.execute("SELECT COALESCE(SUM(size),0) FROM homework_files").fetchone()[0] + size > MAX_TOTAL:
                raise ApiError(507, "Исчерпано место для вложений.")
            inserted = db.execute(
                """INSERT INTO homework_files (id,homework,attempt,name,mime,size,checksum,data)
                   VALUES (?,?,?,?,?,?,?,zeroblob(?))""",
                (attachment, task, attempt, name, mime, size, digest, size),
            )
            with db.blobopen("homework_files", "data", inserted.lastrowid) as blob:
                while chunk := content.read(CHUNK):
                    blob.write(chunk)
            return self.app.json({"id": attachment, "name": name, "size": size}, 201)

    def remove(self, request, teacher, task, attachment):
        self.app.body(request)
        with self.store.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            self.task(db, request, teacher, task, editing=True)
            db.execute(
                """DELETE FROM homework_files WHERE id=? AND homework=? AND (
                     (? AND attempt IS NULL) OR (NOT ? AND attempt IN (
                         SELECT id FROM homework_attempts WHERE homework=? AND status='draft'
                     )))""", (attachment, task, int(teacher), int(teacher), task),
            )
        return self.app.json({})

    @staticmethod
    def can_submit(db, task):
        if task["completed"] or db.execute(
            "SELECT 1 FROM homework_attempts WHERE homework=? AND status='submitted'", (task["id"],),
        ).fetchone():
            raise ApiError(409, "Работа уже сдана или принята.")

    def transition(self, request, teacher, task, action):
        require(teacher == (action == "review"))
        data = self.app.body(request)
        attempt, comment = data.get("attempt"), data.get("comment", "")
        require(is_uuid(attempt) and text_field(comment, 4000, allow_empty=True))
        comment = comment.strip()
        with self.store.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            row = self.task(db, request, teacher, task, editing=True)
            if action == "submit":
                existing = db.execute("SELECT status,comment FROM homework_attempts WHERE homework=? AND id=?",
                                      (task, attempt)).fetchone()
                if existing and existing["status"] != "draft" and existing["comment"] == comment:
                    return self.app.json({})
                self.can_submit(db, row)
                now = int(time.time())
                self.open_draft(db, task, attempt, now)
                require(comment or db.execute("SELECT 1 FROM homework_files WHERE attempt=?", (attempt,)).fetchone(),
                        "Добавьте файл или комментарий к работе.")
                db.execute("""UPDATE homework_attempts SET submitted=?,status='submitted',comment=?,updated=?
                              WHERE id=?""", (now, comment, now, attempt))
            else:
                status, due = data.get("status"), data.get("due")
                require(status in ("accepted", "returned") and (status != "returned" or bool(comment)),
                        "Укажите комментарий для доработки.")
                if due is not None:
                    require(status == "returned" and type(due) is int and int(time.time()) < due <= 253402300799,
                            "Укажите будущий срок доработки.")
                changed = db.execute("""UPDATE homework_attempts SET review=?,status=?
                                        WHERE id=? AND homework=? AND status='submitted'""",
                                     (comment, status, attempt, task))
                if not changed.rowcount:
                    if db.execute("SELECT 1 FROM homework_attempts WHERE id=? AND homework=? AND status=? AND review=?",
                                  (attempt, task, status, comment)).fetchone():
                        return self.app.json({})
                    raise ApiError(409, "Попытка уже проверена или недоступна.")
                if status == "accepted":
                    db.execute("UPDATE homework SET completed=1 WHERE id=?", (task,))
                elif due is not None:
                    db.execute("UPDATE homework SET due=?,reminder='pending',claim_at=NULL WHERE id=?", (due, task))
        return self.app.json({})
