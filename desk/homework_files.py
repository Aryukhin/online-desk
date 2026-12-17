"""Private homework attachments and submission attempts."""
import hashlib
import json
import os
import re
import shutil
import sqlite3
import tempfile
import threading
import time
from contextlib import ExitStack, contextmanager
from dataclasses import dataclass
from errno import ENOSPC
from pathlib import Path, PurePath
from typing import BinaryIO
from urllib.parse import quote, unquote
from zipfile import BadZipFile, ZipFile

from PIL import Image, ImageOps

from .protocol import ApiError, is_uuid, require, text_field

CHUNK = 64 * 1024
MAX_FILE = 10 * 1024 * 1024
MAX_DOCUMENTS = 5
ASSIGNMENT_CONTENT_TYPE = "application/vnd.online-desk.homework-file"
MAX_METADATA = 32 * 1024
MAX_TOTAL = 256 * 1024 * 1024
DISK_RESERVE = 128 * 1024 * 1024
DRAFT_AGE = 7 * 86400
PHOTO_MIMES = {"image/jpeg": "JPEG", "image/png": "PNG"}
PDF_PHOTO_EDGE = 2600
MAX_PDF_PIXELS = {"JPEG": 64_000_000, "PNG": 25_000_000}
MIMES = {
    ".pdf": "application/pdf", ".png": "image/png", ".jpg": "image/jpeg", ".jpeg": "image/jpeg",
    ".docx": "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
}
STATUSES = ("assigned", "submitted", "returned", "accepted")


def _env_limit(name, default, *, minimum=1):
    raw = os.environ.get(name)
    if raw is None or not raw.strip():
        return default
    raw = raw.strip()
    if raw.isascii() and raw.isdecimal():
        value = int(raw)
        if value >= minimum:
            return value
    return default


def homework_limits():
    return {
        "max_file": _env_limit("DESK_HOMEWORK_MAX_FILE", MAX_FILE, minimum=1),
        "max_documents": _env_limit("DESK_HOMEWORK_MAX_DOCUMENTS", MAX_DOCUMENTS, minimum=1),
        "max_total": _env_limit("DESK_HOMEWORK_MAX_TOTAL", MAX_TOTAL, minimum=1),
        "disk_reserve": _env_limit("DESK_HOMEWORK_DISK_RESERVE", DISK_RESERVE, minimum=0),
    }


def _format_size_limit(size_bytes):
    if size_bytes % (1024 * 1024) == 0:
        return f"{size_bytes // (1024 * 1024)} МиБ"
    if size_bytes % 1024 == 0:
        return f"{size_bytes // 1024} КиБ"
    return f"{size_bytes} Б"


def _document_limit_message(is_student, max_documents):
    if max_documents == 5:
        return "Прикрепите до пяти документов." if is_student else "Прикрепите до пяти файлов."
    return f"Прикрепите не более {max_documents} документов." if is_student else f"Прикрепите не более {max_documents} файлов."


def homework_status(completed, submission_status):
    if completed:
        return "accepted"
    if submission_status in ("submitted", "returned"):
        return submission_status
    return "assigned"


def allowed_transitions(current, has_attempt):
    if not has_attempt:
        return ["accepted"] if current == "assigned" else ["assigned"]
    return [state for state in ("submitted", "returned", "accepted") if state != current]


def append_review(existing, comment):
    if not comment:
        return existing
    return f"{existing}\n\n{comment}" if existing else comment


def _valid_pdf(stream, head, size):
    if not re.match(rb"%PDF-[12]\.[0-9][\r\n]", head):
        return False
    tail_start = max(0, size - 1024)
    stream.seek(tail_start)
    tail = stream.read(1024)
    match = re.search(rb"startxref[\r\n\s]+(\d+)[\r\n\s]+%%EOF[\r\n\s]*$", tail)
    if not match:
        return False
    xref_offset = int(match.group(1))
    if not (8 <= xref_offset < size):
        return False
    stream.seek(xref_offset)
    xref_head = stream.read(min(4096, size - xref_offset))
    if re.match(rb"\s*xref[\r\n\s]", xref_head):
        trailer_offset = max(xref_offset, size - 4096)
        stream.seek(trailer_offset)
        trailer_chunk = stream.read(size - trailer_offset)
        return b"trailer" in trailer_chunk and b"/Root" in trailer_chunk
    return bool(re.match(rb"\s*\d+\s+\d+\s+obj\b", xref_head) and b"/XRef" in xref_head and b"/Root" in xref_head)


def file_type(name, stream, size):
    suffix = PurePath(name).suffix.lower()
    head = stream.read(32)
    if suffix == ".pdf" and _valid_pdf(stream, head, size):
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


def append_photo_to_pdf(photo, mime, target, *, append):
    image_format = PHOTO_MIMES[mime]
    with Image.open(photo, formats=[image_format]) as image:
        width, height = image.size
        if width * height > MAX_PDF_PIXELS[image_format]:
            raise ApiError(413, "Разрешение фото слишком велико для PDF.")
        if image_format == "JPEG":
            scale = min(1, PDF_PHOTO_EDGE / max(width, height))
            image.draft("RGB", (max(1, round(width * scale)), max(1, round(height * scale))))
        image.thumbnail((PDF_PHOTO_EDGE, PDF_PHOTO_EDGE), Image.Resampling.LANCZOS)
        ImageOps.exif_transpose(image, in_place=True)

        if "A" in image.getbands() or "transparency" in image.info:
            with image.convert("RGBA") as rgba, rgba.getchannel("A") as opacity:
                page = Image.new("RGB", image.size, "white")
                page.paste(rgba, mask=opacity)
        else:
            page = image.convert("RGB")
        with page:
            page.save(target, format="PDF", append=append, resolution=160, quality=92,
                      title="Решение домашнего задания")


def download_headers(mime, name):
    return [("Content-Type", mime), ("Cache-Control", "no-store"),
            ("Content-Disposition", "attachment; filename*=UTF-8''" + quote(name, safe=""))]


@dataclass(frozen=True)
class UploadedFile:
    name: str
    mime: str
    size: int
    checksum: str
    content: BinaryIO


class FileDownload:
    def __init__(self, stack, stream, size):
        self.stack, self.stream, self.size = stack, stream, size

    def __len__(self):
        return self.size

    def __iter__(self):
        try:
            while chunk := self.stream.read(CHUNK):
                yield chunk
        finally:
            self.close()

    def close(self):
        self.stack.close()


def content_length(request):
    length = request.get("CONTENT_LENGTH", "")
    require(length.isascii() and length.isdecimal() and len(length) <= 12, "Укажите размер файла.")
    return int(length)


def read_prefixed_upload(request, content_type, missing_type_message, missing_data_message, invalid_data_message,
                         *, max_file=None):
    if request.get("CONTENT_TYPE", "").split(";")[0].strip() != content_type:
        raise ApiError(415, missing_type_message)
    length = content_length(request)
    limit = MAX_FILE if max_file is None else max_file
    if length > limit + MAX_METADATA + 4:
        raise ApiError(413, f"Файл превышает {_format_size_limit(limit)}.")
    stream = request["wsgi.input"]
    require(length > 4, missing_data_message)
    # A big-endian metadata length and a JSON record precede the streamed file.
    prefix = stream.read(4)
    require(len(prefix) == 4)
    metadata_length = int.from_bytes(prefix, "big")
    require(0 < metadata_length <= MAX_METADATA and metadata_length < length - 4)
    metadata = stream.read(metadata_length)
    require(len(metadata) == metadata_length)
    try:
        data = json.loads(metadata)
    except (ValueError, RecursionError):
        raise ApiError(400, invalid_data_message) from None
    require(isinstance(data, dict), invalid_data_message)
    return data, stream, length - 4 - metadata_length


@contextmanager
def receive_file(directory, stream, name, size, *, max_file=None, disk_reserve=None):
    if isinstance(name, str):
        name = name.strip()
    require(text_field(name, 200) and not any(ord(ch) < 32 or ch in "/\\" for ch in name)
            and PurePath(name).suffix.lower() in MIMES, "Выберите PDF, PNG, JPEG или DOCX.")
    require(size > 0, "Файл пуст или обрезан.")
    limit = MAX_FILE if max_file is None else max_file
    if size > limit:
        raise ApiError(413, f"Файл превышает {_format_size_limit(limit)}.")
    reserve = DISK_RESERVE if disk_reserve is None else disk_reserve
    if shutil.disk_usage(directory).free < reserve + 4 * size:
        raise ApiError(507, "На сервере недостаточно места для загрузки.")
    try:
        with tempfile.TemporaryFile(dir=directory) as content:
            digest = hashlib.sha256()
            remaining = size
            while remaining:
                chunk = stream.read(min(remaining, CHUNK))
                require(chunk, "Не удалось получить файл целиком.")
                remaining -= len(chunk)
                digest.update(chunk)
                content.write(chunk)
            content.seek(0)
            mime = file_type(name, content, size)
            content.seek(0)
            yield UploadedFile(name, mime, size, digest.hexdigest(), content)
    except (OSError, sqlite3.OperationalError) as error:
        if getattr(error, "sqlite_errorcode", None) == sqlite3.SQLITE_FULL or getattr(error, "errno", None) == ENOSPC:
            raise ApiError(507, "На сервере недостаточно места для загрузки.") from error
        raise


def write_blob(db, table, column, rowid, stream):
    with db.blobopen(table, column, rowid) as blob:
        while chunk := stream.read(CHUNK):
            blob.write(chunk)


class HomeworkFiles:
    def __init__(self, school):
        self.school = school
        self.store = school.store
        self.app = school.app
        self.photo_pdf_lock = threading.Lock()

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
            if action == "photos-pdf":
                return self.download_photos(request, teacher, task, attachment)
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
        if method == "POST" and not attachment and action in ("submit", "review", "status"):
            return self.transition(request, teacher, task, action)
        raise ApiError(404, "Страница не найдена.")

    @staticmethod
    def latest_attempt(db, task):
        return db.execute(
            """SELECT id,submitted,comment,review,review_due,status FROM homework_attempts
               WHERE homework=? AND status!='draft' ORDER BY submitted DESC,rowid DESC LIMIT 1""",
            (task,),
        ).fetchone()

    @staticmethod
    def apply_status(db, task, latest, status, comment, due, expected_revision=None):
        completed = int(status == "accepted")
        rev_clause = " AND revision=?" if expected_revision is not None else ""
        rev_param = (expected_revision,) if expected_revision is not None else ()
        if due is not None:
            updated = db.execute(
                f"UPDATE homework SET completed=?,due=?,reminder='pending',claim_at=NULL,revision=revision+1 WHERE id=?{rev_clause}",
                (completed, due, task, *rev_param),
            )
        else:
            updated = db.execute(
                f"UPDATE homework SET completed=?,revision=revision+1 WHERE id=?{rev_clause}",
                (completed, task, *rev_param),
            )
        if updated.rowcount == 0:
            raise ApiError(409, "Статус задания уже изменился. Обновите карточку.")
        if latest is not None:
            db.execute(
                "UPDATE homework_attempts SET status=?,review=?,review_due=? WHERE id=?",
                (status, append_review(latest["review"], comment), due, latest["id"]),
            )

    @staticmethod
    def client_limits():
        limits = homework_limits()
        return {"maxFile": limits["max_file"], "maxDocuments": limits["max_documents"]}

    def metadata(self, db, row, teacher):
        task = row["id"]
        attempts = {item["id"]: {**dict(item), "files": []} for item in db.execute(
            """SELECT id,submitted,comment,review,status,version FROM homework_attempts
               WHERE homework=? AND (?=0 OR status!='draft')
               ORDER BY CASE WHEN status='draft' THEN 1 ELSE 0 END, version, submitted, rowid""",
            (task, int(teacher)),
        )}
        materials = []
        for item in db.execute("""SELECT id,name,mime,size,attempt,author,created FROM homework_files
                                  WHERE homework=? ORDER BY rowid""", (task,)):
            meta = {key: item[key] for key in ("id", "name", "mime", "size", "author", "created")}
            if item["attempt"] is None:
                materials.append(meta)
            elif item["attempt"] in attempts:
                attempts[item["attempt"]]["files"].append(meta)
        non_draft = [item for item in attempts.values() if item["status"] != "draft"]
        latest = non_draft[-1] if non_draft else None
        status = homework_status(row["completed"], latest["status"] if latest else None)
        editable = bool(row["active"])
        return {
            "files": materials,
            "attempts": list(attempts.values()),
            "completed": bool(row["completed"]),
            "editable": editable,
            "status": status,
            "due": row["due"],
            "revision": row["revision"],
            "transitions": allowed_transitions(status, latest is not None) if (teacher and editable) else [],
            "limits": self.client_limits(),
        }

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
            headers = download_headers(row["mime"], row["name"])
            return 200, headers, FileDownload(stack.pop_all(), blob, row["size"])

    def download_photos(self, request, teacher, task, attempt):
        with ExitStack() as stack:
            with self.store.connect() as db:
                db.execute("BEGIN")
                self.task(db, request, teacher, task)
                photos = db.execute(
                    """SELECT f.rowid,f.name,f.mime FROM homework_files f
                       JOIN homework_attempts a ON a.id=f.attempt AND a.homework=f.homework
                       WHERE a.id=? AND a.homework=? AND (?=0 OR a.status!='draft')
                         AND f.mime IN ('image/jpeg','image/png')
                       ORDER BY f.rowid""",
                    (attempt, task, int(teacher)),
                ).fetchall()
                if not photos:
                    raise ApiError(404, "В этой попытке нет доступных фотографий.")
                if not self.photo_pdf_lock.acquire(blocking=False):
                    raise ApiError(503, "Уже готовится другой PDF. Повторите скачивание через несколько секунд.")
                try:
                    folder = stack.enter_context(tempfile.TemporaryDirectory(dir=self.store.path.parent))
                    target = Path(folder) / "photos.pdf"
                    for index, photo in enumerate(photos):
                        with db.blobopen("homework_files", "data", photo["rowid"], readonly=True) as blob:
                            try:
                                append_photo_to_pdf(blob, photo["mime"], target, append=index > 0)
                            except (OSError, ValueError, SyntaxError, Image.DecompressionBombError) as error:
                                if getattr(error, "errno", None) == ENOSPC:
                                    raise
                                raise ApiError(422, f"Не удалось добавить в PDF файл «{photo['name']}». "
                                               "Скачайте оригинал или попросите переслать фото.") from None
                except OSError as error:
                    if error.errno == ENOSPC:
                        raise ApiError(507, "На сервере недостаточно места для создания PDF.") from None
                    raise
                finally:
                    self.photo_pdf_lock.release()
            file = stack.enter_context(target.open("rb"))
            headers = download_headers("application/pdf", f"Решение-{attempt[:8]}.pdf")
            return 200, headers, FileDownload(stack.pop_all(), file, target.stat().st_size)

    def open_draft(self, db, task, attempt, now):
        row = db.execute("SELECT homework,status FROM homework_attempts WHERE id=?", (attempt,)).fetchone()
        if row:
            if row["homework"] != task or row["status"] != "draft":
                raise ApiError(409, "Эта попытка уже отправлена.")
            db.execute("UPDATE homework_attempts SET updated=? WHERE id=?", (now, attempt))
        else:
            if db.execute("SELECT 1 FROM homework_attempts WHERE homework=? AND status='draft'", (task,)).fetchone():
                raise ApiError(409, "Уже открыт черновик. Загрузите список файлов заново.")
            version = db.execute(
                "SELECT COALESCE(MAX(version), 0) + 1 FROM homework_attempts WHERE homework=?", (task,),
            ).fetchone()[0]
            db.execute(
                "INSERT INTO homework_attempts (id,homework,updated,version) VALUES (?,?,?,?)",
                (attempt, task, now, version),
            )

    @staticmethod
    def content_length(request):
        return content_length(request)

    @contextmanager
    def receive_file(self, stream, name, size, *, limits=None):
        active = homework_limits() if limits is None else limits
        with receive_file(
            self.store.path.parent, stream, name, size,
            max_file=active["max_file"], disk_reserve=active["disk_reserve"],
        ) as uploaded:
            yield uploaded

    def upload(self, request, teacher, task, attachment):
        try:
            name = unquote(request.get("HTTP_X_DESK_FILE_NAME", ""), errors="strict")
        except UnicodeError:
            raise ApiError(400, "Имя файла содержит недопустимые символы.") from None
        attempt = request.get("HTTP_X_DESK_ATTEMPT")
        require(attempt is None if teacher else is_uuid(attempt))
        replace = request.get("HTTP_X_DESK_REPLACE")
        if replace is not None:
            require(is_uuid(replace) and replace != attachment, "Некорректный идентификатор заменяемого файла.")
        with self.store.connect() as db:
            self.task(db, request, teacher, task, editing=True)

        limits = homework_limits()
        size = self.content_length(request)
        with self.receive_file(request["wsgi.input"], name, size, limits=limits) as uploaded, self.store.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            row = self.task(db, request, teacher, task, editing=True)
            return self.attach(db, row, attachment, attempt, uploaded, replace=replace, limits=limits)

    def save_assignment(self, request, board_id):
        with self.store.connect() as db:
            self.app.teacher(db, request)
        limits = homework_limits()
        data, stream, file_size = read_prefixed_upload(
            request, ASSIGNMENT_CONTENT_TYPE, "Укажите данные задания и файл.",
            "Не удалось получить данные задания.", "Некорректные данные задания.",
            max_file=limits["max_file"],
        )
        require(is_uuid(data.get("attachment")) and is_uuid(data.get("id")) and "action" not in data)
        with self.receive_file(stream, data.get("filename"), file_size, limits=limits) as uploaded:
            with self.store.connect() as db:
                db.execute("BEGIN IMMEDIATE")
                board, _ = self.app.access(db, request, board_id)
                assigned = self.school.assigned_student(db, board["root"])
                return self.school.homework(db, board, assigned, True, "POST", data,
                                            material=(data["attachment"], uploaded))

    def attach(self, db, homework, attachment, attempt, uploaded, replace=None, limits=None):
        task = homework["id"]
        active = homework_limits() if limits is None else limits
        old = db.execute(
            "SELECT id,homework,attempt,name,mime,size,checksum,author,created FROM homework_files WHERE id=?",
            (attachment,),
        ).fetchone()
        if old:
            if (old["homework"], old["attempt"], old["name"], old["checksum"]) == (
                task, attempt, uploaded.name, uploaded.checksum,
            ):
                if replace is not None and db.execute("SELECT 1 FROM homework_files WHERE id=?", (replace,)).fetchone():
                    raise ApiError(409, "Идентификатор загрузки уже используется.")
                return self.app.json({key: old[key] for key in ("id", "name", "mime", "size", "author", "created")})
            raise ApiError(409, "Идентификатор загрузки уже используется.")
        now = int(time.time())
        db.execute("DELETE FROM homework_attempts WHERE status='draft' AND updated<?", (now - DRAFT_AGE,))
        if attempt is not None:
            self.can_submit(db, homework)
            self.open_draft(db, task, attempt, now)
        replaced = None
        if replace is not None:
            is_teacher = int(attempt is None)
            replaced = db.execute(
                """SELECT f.id, f.size, f.mime, f.attempt FROM homework_files f
                   LEFT JOIN homework_attempts a ON a.id=f.attempt
                   WHERE f.id=? AND f.homework=? AND (
                       (? AND f.attempt IS NULL)
                       OR (NOT ? AND f.attempt=? AND a.status='draft')
                   )""",
                (replace, task, is_teacher, is_teacher, attempt),
            ).fetchone()
            if replaced is None:
                raise ApiError(404, "Заменяемый файл не найден.")
        if attempt is None or uploaded.mime not in PHOTO_MIMES:
            exclude_sql = " AND id!=?" if replaced is not None else ""
            exclude_param = (replaced["id"],) if replaced is not None else ()
            count = db.execute(
                f"""SELECT count(*) FROM homework_files
                    WHERE homework=? AND attempt IS ? AND (attempt IS NULL OR mime NOT IN (?,?)){exclude_sql}""",
                (task, attempt, *PHOTO_MIMES, *exclude_param),
            ).fetchone()[0]
            if count >= active["max_documents"]:
                raise ApiError(409, _document_limit_message(attempt is not None, active["max_documents"]))
        used = db.execute("SELECT COALESCE(SUM(size),0) FROM homework_files").fetchone()[0]
        replaced_size = replaced["size"] if replaced is not None else 0
        if used - replaced_size + uploaded.size > active["max_total"]:
            raise ApiError(507, "Исчерпано место для вложений.")
        author = "teacher" if attempt is None else "student"
        inserted = db.execute(
            """INSERT INTO homework_files (id,homework,attempt,name,mime,size,checksum,author,created,data)
               VALUES (?,?,?,?,?,?,?,?,?,zeroblob(?))""",
            (attachment, task, attempt, uploaded.name, uploaded.mime, uploaded.size,
             uploaded.checksum, author, now, uploaded.size),
        )
        write_blob(db, "homework_files", "data", inserted.lastrowid, uploaded.content)
        if replaced is not None:
            db.execute("DELETE FROM homework_files WHERE id=?", (replaced["id"],))
        return self.app.json({
            "id": attachment, "name": uploaded.name, "mime": uploaded.mime,
            "size": uploaded.size, "author": author, "created": now,
        }, 201)

    def remove(self, request, teacher, task, attachment):
        self.app.body(request)
        with self.store.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            row = self.task(db, request, teacher, task, editing=True)
            removed = db.execute(
                """DELETE FROM homework_files WHERE id=? AND homework=? AND (
                     (? AND attempt IS NULL) OR (NOT ? AND attempt IN (
                         SELECT id FROM homework_attempts WHERE homework=? AND status='draft'
                     )))""", (attachment, task, int(teacher), int(teacher), task),
            )
            if teacher and removed.rowcount and not row["text"].strip():
                require(db.execute("SELECT 1 FROM homework_files WHERE homework=? AND attempt IS NULL", (task,)).fetchone(),
                        "Сначала добавьте описание или прикрепите другой файл.")
        return self.app.json({})

    @staticmethod
    def can_submit(db, task):
        if task["completed"] or db.execute(
            "SELECT 1 FROM homework_attempts WHERE homework=? AND status='submitted'", (task["id"],),
        ).fetchone():
            raise ApiError(409, "Работа уже сдана или принята.")

    def transition(self, request, teacher, task, action):
        if action == "submit" and teacher:
            raise ApiError(403, "Это действие доступно ученику.")
        if action in ("review", "status") and not teacher:
            raise ApiError(403, "Это действие доступно преподавателю.")
        data = self.app.body(request)
        attempt, comment = data.get("attempt"), data.get("comment", "")
        require(text_field(comment, 4000, allow_empty=True))
        comment = comment.strip()
        if action == "submit":
            require(is_uuid(attempt))
            with self.store.connect() as db:
                db.execute("BEGIN IMMEDIATE")
                row = self.task(db, request, False, task, editing=True)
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
                db.execute("UPDATE homework SET revision=revision+1 WHERE id=?", (task,))
            return self.app.json({})

        status, due = data.get("status"), data.get("due")
        if action == "review":
            revision = data.get("revision")
            require(is_uuid(attempt))
            require(type(revision) is int and revision >= 0)
            require(status in ("accepted", "returned") and (status != "returned" or bool(comment)),
                    "Укажите комментарий для доработки.")
            if due is not None:
                require(status == "returned" and type(due) is int and int(time.time()) < due <= 253402300799,
                        "Укажите будущий срок доработки.")
            with self.store.connect() as db:
                db.execute("BEGIN IMMEDIATE")
                row = self.task(db, request, True, task, editing=True)
                latest = self.latest_attempt(db, task)
                if latest is None or latest["id"] != attempt:
                    raise ApiError(409, "Попытка уже проверена или недоступна.")
                if not row["completed"] and latest["status"] == "submitted":
                    if revision != row["revision"]:
                        raise ApiError(409, "Статус задания уже изменился. Обновите карточку.")
                    self.apply_status(db, task, latest, status, comment, due, expected_revision=revision)
                elif not (bool(row["completed"]) == (status == "accepted") and latest["status"] == status
                          and latest["review_due"] == due and (due is None or row["due"] == due)
                          and row["revision"] == revision + 1
                          and (latest["review"] == comment or (comment and latest["review"].endswith("\n\n" + comment)))):
                    raise ApiError(409, "Попытка уже проверена или недоступна.")
                updated = db.execute("SELECT h.*, 1 AS active FROM homework h WHERE h.id=?", (task,)).fetchone()
                return self.app.json(self.metadata(db, updated, True))

        expected_status = data.get("expectedStatus")
        revision = data.get("revision")
        require(attempt is None or is_uuid(attempt))
        require(expected_status in STATUSES and status in STATUSES)
        require(type(revision) is int and revision >= 0)
        with self.store.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            row = self.task(db, request, True, task, editing=True)
            latest = self.latest_attempt(db, task)
            current = homework_status(row["completed"], latest["status"] if latest else None)
            latest_id = latest["id"] if latest else None
            if expected_status != current or attempt != latest_id or revision != row["revision"]:
                raise ApiError(409, "Статус задания уже изменился. Обновите карточку.")
            require(status in allowed_transitions(current, latest is not None), "Недопустимый переход статуса.")
            if latest is None:
                require(not comment, "Комментарий можно добавить только к сданной работе.")
            if status == "returned":
                require(bool(comment), "Укажите комментарий для доработки.")
            if due is not None:
                require(status == "returned" and type(due) is int and int(time.time()) < due <= 253402300799,
                        "Укажите будущий срок доработки.")
            self.apply_status(db, task, latest, status, comment, due, expected_revision=revision)
            updated = db.execute("SELECT h.*, 1 AS active FROM homework h WHERE h.id=?", (task,)).fetchone()
            return self.app.json(self.metadata(db, updated, True))
