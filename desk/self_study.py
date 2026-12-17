"""Private teacher self-study tracks, ordered topics, links and file materials."""
import ipaddress
import re
import time
from contextlib import ExitStack
from datetime import date
from urllib.parse import urlsplit

from .homework_files import (
    DISK_RESERVE,
    FileDownload,
    MAX_FILE,
    MAX_TOTAL,
    download_headers,
    read_prefixed_upload,
    receive_file,
    write_blob,
)
from .protocol import ApiError, is_uuid, require, text_field

SELF_STUDY_FILE_CONTENT_TYPE = "application/vnd.online-desk.self-study-file"
MAX_TRACKS = 50
MAX_TOPICS = 100
MAX_MATERIALS = 500
_HOST_LABEL = re.compile(r"^[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?$", re.ASCII)
_IPV6_HOST_PORT = re.compile(r"^\[([^\]]+)\](?::([0-9]+))?$", re.ASCII)
_URL_ERROR = "Разрешены только корректные ссылки с адресом http:// или https://."
_CONFLICT_ERROR = "Направление изменилось в другой вкладке. Обновите страницу."


def validate_due(value):
    if value is None:
        return None
    require(isinstance(value, str) and len(value) == 10, "Укажите корректную дату.")
    try:
        require(date.fromisoformat(value).isoformat() == value, "Укажите корректную дату.")
    except ValueError:
        raise ApiError(400, "Укажите корректную дату.") from None
    return value


def validate_url(value):
    require(isinstance(value, str), _URL_ERROR)
    url = value.strip()
    require(
        1 <= len(url) <= 2000
        and url.lower().startswith(("http://", "https://"))
        and not any(ord(ch) <= 32 or ord(ch) == 127 or 0xD800 <= ord(ch) <= 0xDFFF for ch in url),
        _URL_ERROR,
    )
    try:
        parsed = urlsplit(url)
        port = parsed.port
    except ValueError:
        raise ApiError(400, _URL_ERROR) from None
    netloc = parsed.netloc
    require(
        parsed.scheme.lower() in ("http", "https")
        and bool(netloc)
        and "\\" not in netloc
        and netloc.count("@") <= 1
        and (port is None or 1 <= port <= 65535),
        _URL_ERROR,
    )
    host_port = netloc.rsplit("@", 1)[-1]
    require(bool(host_port), _URL_ERROR)
    if host_port.startswith("["):
        match = _IPV6_HOST_PORT.fullmatch(host_port)
        require(match is not None and "%" not in match[1], _URL_ERROR)
        try:
            ipaddress.IPv6Address(match[1])
        except ValueError:
            raise ApiError(400, _URL_ERROR) from None
        if match[2] is not None:
            require(1 <= int(match[2]) <= 65535, _URL_ERROR)
        return url

    require("[" not in host_port and "]" not in host_port, _URL_ERROR)
    if ":" in host_port:
        host, port_str = host_port.rsplit(":", 1)
        require(
            ":" not in host
            and port_str.isascii()
            and port_str.isdecimal()
            and 1 <= int(port_str) <= 65535,
            _URL_ERROR,
        )
    else:
        host = host_port

    require(bool(host) and not host.startswith(".") and ".." not in host and "%" not in host, _URL_ERROR)
    host_no_dot = host[:-1] if host.endswith(".") else host
    require(bool(host_no_dot), _URL_ERROR)
    if all(ch in "0123456789." for ch in host_no_dot):
        require(not host.endswith("."), _URL_ERROR)
        try:
            ipaddress.IPv4Address(host_no_dot)
        except ValueError:
            raise ApiError(400, _URL_ERROR) from None
        return url

    try:
        ascii_host = host_no_dot.encode("idna").decode("ascii").lower()
    except UnicodeError:
        raise ApiError(400, _URL_ERROR) from None
    labels = ascii_host.split(".")
    require(
        len(ascii_host) <= 253
        and all(_HOST_LABEL.fullmatch(label) for label in labels)
        and not labels[-1].isdigit(),
        _URL_ERROR,
    )
    return url


def validate_topic_id(value):
    if value is None:
        return None
    require(is_uuid(value), "Некорректный идентификатор темы.")
    return value


def validate_topic_item(item, extra_keys=()):
    allowed_keys = {"id", "title", "description", "notes", "nextStep", "status", "due", *extra_keys}
    require(isinstance(item, dict) and set(item) <= allowed_keys and {"id", "title", "status"} <= set(item))
    topic_id = item["id"]
    require(is_uuid(topic_id), "Некорректный идентификатор темы.")
    topic_title = item["title"]
    description = item.get("description", "")
    notes = item.get("notes", "")
    next_step = item.get("nextStep", "")
    status = item["status"]
    require(text_field(topic_title, 100), "Укажите название темы до 100 символов.")
    require(text_field(description, 1500, allow_empty=True), "Сократите описание до 1500 символов.")
    require(text_field(notes, 12000, allow_empty=True), "Сократите конспект до 12 000 символов.")
    require(text_field(next_step, 1000, allow_empty=True), "Сократите следующий шаг до 1000 символов.")
    require(status in ("done", "current", "next"), "Некорректный статус темы.")
    due = validate_due(item.get("due"))
    return {
        "id": topic_id,
        "title": topic_title.strip(),
        "description": description.strip(),
        "notes": notes.strip(),
        "nextStep": next_step.strip(),
        "status": status,
        "due": due,
    }


def validate_track(data):
    require(isinstance(data, dict) and set(data) <= {"id", "revision", "title", "goal", "topics"})
    track_id = data.get("id")
    revision = data.get("revision")
    title = data.get("title")
    goal = data.get("goal", "")
    require(is_uuid(track_id), "Некорректный идентификатор направления.")
    require(type(revision) is int and revision >= 0, "Некорректная версия направления.")
    require(text_field(title, 100), "Укажите название направления до 100 символов.")
    require(text_field(goal, 500, allow_empty=True), "Сократите цель до 500 символов.")
    if "topics" not in data:
        return {"id": track_id, "revision": revision, "title": title.strip(), "goal": goal.strip(), "topics": None}
    raw_topics = data["topics"]
    require(isinstance(raw_topics, list) and len(raw_topics) <= MAX_TOPICS, "В направлении может быть до 100 тем.")

    seen = set()
    current = 0
    topics = []
    for item in raw_topics:
        topic = validate_topic_item(item)
        require(topic["id"] not in seen, "Идентификатор темы должен быть уникальным.")
        seen.add(topic["id"])
        current += topic["status"] == "current"
        topics.append(topic)
    require(current <= 1, "Выберите одну текущую тему.")
    if not current:
        for item in topics:
            if item["status"] == "next":
                item["status"] = "current"
                break
    return {"id": track_id, "revision": revision, "title": title.strip(), "goal": goal.strip(), "topics": topics}


class SelfStudy:
    def __init__(self, app):
        self.app = app
        self.store = app.store

    def route(self, request, method, path):
        if path == "/api/teacher/self-study" and method == "GET":
            with self.store.connect() as db:
                db.execute("BEGIN")
                self.app.teacher(db, request)
                return self.app.json(self.snapshot(db))

        download_match = re.fullmatch(r"/api/teacher/self-study/files/([^/]+)", path)
        if download_match and method == "GET":
            return self.download_file(request, download_match[1])

        with self.store.connect() as db:
            self.app.teacher(db, request)

        if path == "/api/teacher/self-study/tracks" and method == "POST":
            return self.save_track(request)

        save_topic = re.fullmatch(r"/api/teacher/self-study/tracks/([^/]+)/topics", path)
        if save_topic and method == "POST" and is_uuid(save_topic[1]):
            return self.save_topic(request, save_topic[1])

        delete_topic = re.fullmatch(r"/api/teacher/self-study/tracks/([^/]+)/topics/([^/]+)/delete", path)
        if delete_topic and method == "POST" and is_uuid(delete_topic[1]) and is_uuid(delete_topic[2]):
            return self.delete_topic(request, delete_topic[1], delete_topic[2])

        delete_track = re.fullmatch(r"/api/teacher/self-study/tracks/([^/]+)/delete", path)
        if delete_track and method == "POST" and is_uuid(delete_track[1]):
            return self.delete_track(request, delete_track[1])

        if path == "/api/teacher/self-study/links" and method == "POST":
            return self.save_link(request)

        if path == "/api/teacher/self-study/files" and method == "POST":
            return self.upload_file(request)

        delete_material = re.fullmatch(r"/api/teacher/self-study/materials/([^/]+)/delete", path)
        if delete_material and method == "POST" and is_uuid(delete_material[1]):
            return self.delete_material(request, delete_material[1])

        raise ApiError(404, "Страница не найдена.")

    @staticmethod
    def _material_record(row):
        return {
            "id": row["id"],
            "topicId": row["topic"],
            "kind": row["kind"],
            "title": row["title"],
            "description": row["description"],
            "url": row["url"],
            "filename": row["name"],
            "mime": row["mime"],
            "size": row["size"],
            "created": row["created"],
        }

    def snapshot(self, db):
        track_rows = db.execute(
            "SELECT id,title,goal,revision FROM self_study_tracks ORDER BY position,rowid"
        ).fetchall()
        tracks = {
            row["id"]: {
                "id": row["id"],
                "title": row["title"],
                "goal": row["goal"],
                "revision": row["revision"],
                "topics": [],
            }
            for row in track_rows
        }
        topic_rows = db.execute(
            """SELECT id,track,title,description,notes,next_step,status,due
               FROM self_study_topics ORDER BY position,rowid"""
        ).fetchall()
        for row in topic_rows:
            track = tracks.get(row["track"])
            if track is not None:
                track["topics"].append({
                    "id": row["id"],
                    "title": row["title"],
                    "description": row["description"],
                    "notes": row["notes"],
                    "nextStep": row["next_step"],
                    "status": row["status"],
                    "due": row["due"],
                })
        material_rows = db.execute(
            """SELECT id,topic,kind,title,description,url,name,mime,size,created
               FROM self_study_materials ORDER BY created DESC,rowid DESC"""
        ).fetchall()
        return {
            "tracks": list(tracks.values()),
            "materials": [self._material_record(row) for row in material_rows],
        }

    def save_track(self, request):
        track = validate_track(self.app.body(request))
        now = int(time.time() * 1000)
        with self.store.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            self.app.teacher(db, request)
            existing = db.execute(
                "SELECT id,revision FROM self_study_tracks WHERE id=?", (track["id"],)
            ).fetchone()
            if existing is None:
                if track["revision"] != 0:
                    raise ApiError(409, _CONFLICT_ERROR)
                count = db.execute("SELECT count(*) FROM self_study_tracks").fetchone()[0]
                if count >= MAX_TRACKS:
                    raise ApiError(409, "Можно создать до 50 направлений.")
                position = db.execute("SELECT COALESCE(MAX(position),0) + 1 FROM self_study_tracks").fetchone()[0]
                db.execute(
                    "INSERT INTO self_study_tracks (id,title,goal,position,revision,updated) VALUES (?,?,?,?,1,?)",
                    (track["id"], track["title"], track["goal"], position, now),
                )
            else:
                if existing["revision"] != track["revision"]:
                    raise ApiError(409, _CONFLICT_ERROR)
                db.execute(
                    "UPDATE self_study_tracks SET title=?,goal=?,revision=revision+1,updated=? WHERE id=?",
                    (track["title"], track["goal"], now, track["id"]),
                )

            if track["topics"] is not None:
                topic_ids = [item["id"] for item in track["topics"]]
                if topic_ids:
                    placeholders = ",".join("?" * len(topic_ids))
                    conflict = db.execute(
                        f"SELECT 1 FROM self_study_topics WHERE track!=? AND id IN ({placeholders}) LIMIT 1",
                        (track["id"], *topic_ids),
                    ).fetchone()
                    if conflict:
                        raise ApiError(409, "Идентификатор темы уже используется в другом направлении.")
                    for index, item in enumerate(track["topics"]):
                        db.execute(
                            """INSERT INTO self_study_topics
                                   (id,track,position,title,description,notes,next_step,status,due)
                               VALUES (?,?,?,?,?,?,?,?,?)
                               ON CONFLICT(id) DO UPDATE SET
                                   position=excluded.position,
                                   title=excluded.title,
                                   description=excluded.description,
                                   notes=excluded.notes,
                                   next_step=excluded.next_step,
                                   status=excluded.status,
                                   due=excluded.due""",
                            (
                                item["id"], track["id"], index, item["title"], item["description"],
                                item["notes"], item["nextStep"], item["status"], item["due"],
                            ),
                        )
                    db.execute(
                        f"DELETE FROM self_study_topics WHERE track=? AND id NOT IN ({placeholders})",
                        (track["id"], *topic_ids),
                    )
                else:
                    db.execute("DELETE FROM self_study_topics WHERE track=?", (track["id"],))
            state = self.snapshot(db)
        saved = next(item for item in state["tracks"] if item["id"] == track["id"])
        return self.app.json({"track": saved, **state})

    def save_topic(self, request, track_id):
        data = self.app.body(request)
        topic = validate_topic_item(data, extra_keys=("revision", "position"))
        revision = data.get("revision")
        position = data.get("position")
        require(type(revision) is int and revision >= 0, "Некорректная версия направления.")
        require(position is None or (type(position) is int and position >= 0), "Некорректная позиция темы.")
        now = int(time.time() * 1000)

        with self.store.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            self.app.teacher(db, request)
            track = db.execute("SELECT revision FROM self_study_tracks WHERE id=?", (track_id,)).fetchone()
            if track is None:
                raise ApiError(404, "Направление не найдено.")
            if track["revision"] != revision:
                raise ApiError(409, _CONFLICT_ERROR)
            if db.execute(
                "SELECT 1 FROM self_study_topics WHERE id=? AND track!=?", (topic["id"], track_id)
            ).fetchone():
                raise ApiError(409, "Идентификатор темы уже используется в другом направлении.")

            rows = db.execute(
                "SELECT id,status FROM self_study_topics WHERE track=? ORDER BY position,rowid",
                (track_id,),
            ).fetchall()
            existing = any(row["id"] == topic["id"] for row in rows)
            if not existing and len(rows) >= MAX_TOPICS:
                raise ApiError(400, "В направлении может быть до 100 тем.")

            others = [{"id": row["id"], "status": row["status"]} for row in rows if row["id"] != topic["id"]]
            target_pos = len(others) if position is None else position
            require(0 <= target_pos <= len(others), "Некорректная позиция темы.")

            if topic["status"] == "current":
                for item in others:
                    if item["status"] == "current":
                        item["status"] = "next"
            elif not any(item["status"] == "current" for item in others):
                promote = next((item for item in others if item["status"] == "next"), None)
                if promote is not None:
                    promote["status"] = "current"
                elif topic["status"] == "next":
                    topic["status"] = "current"

            ordered = others[:target_pos] + [{"id": topic["id"], "status": topic["status"]}] + others[target_pos:]
            db.execute(
                """INSERT INTO self_study_topics
                       (id,track,position,title,description,notes,next_step,status,due)
                   VALUES (?,?,?,?,?,?,?,?,?)
                   ON CONFLICT(id) DO UPDATE SET
                       position=excluded.position,
                       title=excluded.title,
                       description=excluded.description,
                       notes=excluded.notes,
                       next_step=excluded.next_step,
                       status=excluded.status,
                       due=excluded.due""",
                (
                    topic["id"], track_id, target_pos, topic["title"], topic["description"],
                    topic["notes"], topic["nextStep"], topic["status"], topic["due"],
                ),
            )
            for index, item in enumerate(ordered):
                if item["id"] != topic["id"]:
                    db.execute(
                        "UPDATE self_study_topics SET position=?,status=? WHERE id=? AND track=?",
                        (index, item["status"], item["id"], track_id),
                    )
            db.execute(
                "UPDATE self_study_tracks SET revision=revision+1,updated=? WHERE id=?",
                (now, track_id),
            )
            state = self.snapshot(db)
        saved_track = next(item for item in state["tracks"] if item["id"] == track_id)
        saved_topic = next(item for item in saved_track["topics"] if item["id"] == topic["id"])
        return self.app.json({"track": saved_track, "topic": saved_topic, **state})

    def delete_topic(self, request, track_id, topic_id):
        data = self.app.body(request)
        require(set(data) == {"revision"})
        revision = data.get("revision")
        require(type(revision) is int and revision >= 0, "Некорректная версия направления.")
        now = int(time.time() * 1000)

        with self.store.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            self.app.teacher(db, request)
            track = db.execute("SELECT revision FROM self_study_tracks WHERE id=?", (track_id,)).fetchone()
            if track is None:
                raise ApiError(404, "Направление не найдено.")
            if track["revision"] != revision:
                raise ApiError(409, _CONFLICT_ERROR)
            deleted = db.execute(
                "DELETE FROM self_study_topics WHERE id=? AND track=?", (topic_id, track_id)
            ).rowcount
            if not deleted:
                raise ApiError(404, "Тема не найдена.")
            rows = db.execute(
                "SELECT id,status FROM self_study_topics WHERE track=? ORDER BY position,rowid",
                (track_id,),
            ).fetchall()
            remaining = [{"id": row["id"], "status": row["status"]} for row in rows]
            if not any(item["status"] == "current" for item in remaining):
                promote = next((item for item in remaining if item["status"] == "next"), None)
                if promote is not None:
                    promote["status"] = "current"
            for index, item in enumerate(remaining):
                db.execute(
                    "UPDATE self_study_topics SET position=?,status=? WHERE id=? AND track=?",
                    (index, item["status"], item["id"], track_id),
                )
            db.execute(
                "UPDATE self_study_tracks SET revision=revision+1,updated=? WHERE id=?",
                (now, track_id),
            )
            state = self.snapshot(db)
        saved_track = next(item for item in state["tracks"] if item["id"] == track_id)
        return self.app.json({"track": saved_track, **state})

    def delete_track(self, request, track_id):
        self.app.body(request)
        with self.store.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            self.app.teacher(db, request)
            db.execute("DELETE FROM self_study_tracks WHERE id=?", (track_id,))
            return self.app.json(self.snapshot(db))

    def save_link(self, request):
        data = self.app.body(request)
        require(isinstance(data, dict) and set(data) <= {"id", "topicId", "title", "description", "url"})
        material_id = data.get("id")
        topic_id = validate_topic_id(data.get("topicId"))
        title = data.get("title")
        description = data.get("description", "")
        url = validate_url(data.get("url"))
        require(is_uuid(material_id), "Некорректный идентификатор материала.")
        require(text_field(title, 160), "Укажите название материала до 160 символов.")
        require(text_field(description, 1000, allow_empty=True), "Сократите описание до 1000 символов.")
        title, description = title.strip(), description.strip()

        with self.store.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            self.app.teacher(db, request)
            if topic_id is not None and not db.execute(
                "SELECT 1 FROM self_study_topics WHERE id=?", (topic_id,)
            ).fetchone():
                raise ApiError(404, "Тема не найдена.")
            existing = db.execute("SELECT kind FROM self_study_materials WHERE id=?", (material_id,)).fetchone()
            if existing is not None:
                if existing["kind"] != "link":
                    raise ApiError(409, "Идентификатор материала уже используется.")
                db.execute(
                    "UPDATE self_study_materials SET topic=?,title=?,description=?,url=? WHERE id=?",
                    (topic_id, title, description, url, material_id),
                )
                status = 200
            else:
                if db.execute("SELECT count(*) FROM self_study_materials").fetchone()[0] >= MAX_MATERIALS:
                    raise ApiError(409, "Достигнут лимит материалов в библиотеке.")
                db.execute(
                    """INSERT INTO self_study_materials
                           (id,topic,kind,title,description,url,created)
                       VALUES (?,?,'link',?,?,?,?)""",
                    (material_id, topic_id, title, description, url, int(time.time())),
                )
                status = 201
            state = self.snapshot(db)
        material = next(item for item in state["materials"] if item["id"] == material_id)
        return self.app.json({"material": material, **state}, status)

    def upload_file(self, request):
        data, stream, file_size = read_prefixed_upload(
            request, SELF_STUDY_FILE_CONTENT_TYPE, "Укажите данные материала и файл.",
            "Не удалось получить данные материала.", "Некорректные данные материала.",
            max_file=MAX_FILE,
        )
        require(set(data) <= {"id", "topicId", "title", "description", "filename"})
        material_id = data.get("id")
        topic_id = validate_topic_id(data.get("topicId"))
        title = data.get("title")
        description = data.get("description", "")
        require(is_uuid(material_id), "Некорректный идентификатор материала.")
        require(text_field(title, 160), "Укажите название файла до 160 символов.")
        require(text_field(description, 1000, allow_empty=True), "Сократите описание до 1000 символов.")
        title, description = title.strip(), description.strip()

        with receive_file(
            self.store.path.parent, stream, data.get("filename"), file_size,
            max_file=MAX_FILE, disk_reserve=DISK_RESERVE,
        ) as uploaded:
            with self.store.connect() as db:
                db.execute("BEGIN IMMEDIATE")
                self.app.teacher(db, request)
                if topic_id is not None and not db.execute(
                    "SELECT 1 FROM self_study_topics WHERE id=?", (topic_id,)
                ).fetchone():
                    raise ApiError(404, "Тема не найдена.")
                old = db.execute(
                    "SELECT kind,topic,title,description,name,checksum FROM self_study_materials WHERE id=?",
                    (material_id,),
                ).fetchone()
                if old is not None:
                    if (
                        old["kind"] == "file"
                        and (old["topic"], old["title"], old["description"], old["name"], old["checksum"])
                        == (topic_id, title, description, uploaded.name, uploaded.checksum)
                    ):
                        state = self.snapshot(db)
                        material = next(item for item in state["materials"] if item["id"] == material_id)
                        return self.app.json({"material": material, **state})
                    raise ApiError(409, "Идентификатор материала уже используется.")
                if db.execute("SELECT count(*) FROM self_study_materials").fetchone()[0] >= MAX_MATERIALS:
                    raise ApiError(409, "Достигнут лимит материалов в библиотеке.")
                used = db.execute(
                    "SELECT COALESCE(SUM(size),0) FROM self_study_materials WHERE kind='file'"
                ).fetchone()[0]
                if used + uploaded.size > MAX_TOTAL:
                    raise ApiError(507, "Исчерпано место для вложений.")
                inserted = db.execute(
                    """INSERT INTO self_study_materials
                           (id,topic,kind,title,description,name,mime,size,checksum,data,created)
                       VALUES (?,?,'file',?,?,?,?,?,?,zeroblob(?),?)""",
                    (
                        material_id, topic_id, title, description, uploaded.name, uploaded.mime,
                        uploaded.size, uploaded.checksum, uploaded.size, int(time.time()),
                    ),
                )
                write_blob(db, "self_study_materials", "data", inserted.lastrowid, uploaded.content)
                state = self.snapshot(db)
        material = next(item for item in state["materials"] if item["id"] == material_id)
        return self.app.json({"material": material, **state}, 201)

    def download_file(self, request, material_id):
        with ExitStack() as stack:
            db = stack.enter_context(self.store.connect())
            db.execute("BEGIN")
            self.app.teacher(db, request)
            if not is_uuid(material_id):
                raise ApiError(404, "Файл не найден.")
            row = db.execute(
                "SELECT rowid,name,mime,size FROM self_study_materials WHERE id=? AND kind='file'",
                (material_id,),
            ).fetchone()
            if row is None:
                raise ApiError(404, "Файл не найден.")
            blob = stack.enter_context(db.blobopen("self_study_materials", "data", row["rowid"], readonly=True))
            headers = download_headers(row["mime"], row["name"])
            return 200, headers, FileDownload(stack.pop_all(), blob, row["size"])

    def delete_material(self, request, material_id):
        self.app.body(request)
        with self.store.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            self.app.teacher(db, request)
            db.execute("DELETE FROM self_study_materials WHERE id=?", (material_id,))
            return self.app.json(self.snapshot(db))
