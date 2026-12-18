import hmac
import json
import os
import re
import secrets
import threading
import time
import uuid
from http import HTTPStatus
from http.cookies import CookieError, SimpleCookie
from pathlib import Path
from urllib.parse import parse_qs

from .assets import ASSET_ID, IMAGE_SRC, MAX_IMAGE_BYTES, canonical_image, save_image
from .learning import MATERIALS, update_course
from .messaging import Messengers
from .protocol import TOKEN, ApiError, is_uuid, require, text_field
from .school import School
from .self_study import SelfStudy
from .sms import SmsRu
from .store import DEFAULT_LINK_ID, SESSION_AGE, Store, digest, encode


STATIC = Path(__file__).with_name("static")
SESSION = "desk_session"
LIVE_WINDOW = 3
PREVIEW_WINDOW = 15
LASER_WINDOW = 2
FOLLOW_WINDOW = 15
PARTICIPANT_WINDOW = 60
EVENT_BATCH = 200
MAX_PREVIEWS_PER_ACTOR = 64
RESUME_TOKEN = re.compile(r"[0-9a-f]{64}", re.ASCII)


def number(value, lower=-1e7, upper=1e7):
    return type(value) in (float, int) and lower <= value <= upper


def board_object(value, preview=False):
    require(isinstance(value, dict))
    kind = value.get("type")
    if kind == "image":
        require(not preview)
        require(number(value.get("x")) and number(value.get("y")))
        require(number(value.get("w"), 1, 20000) and number(value.get("h"), 1, 20000))
        src, asset = value.get("src"), value.get("asset")
        if asset is not None:
            require(isinstance(asset, str) and ASSET_ID.fullmatch(asset))
        else:
            require(isinstance(src, str) and len(src) <= 1_200_000 and IMAGE_SRC.fullmatch(src))
        keys = ("type", "x", "y", "w", "h", "asset" if asset is not None else "src")
        out = {key: value[key] for key in keys}
        if "pinned" in value:
            require(type(value["pinned"]) is bool)
            out["pinned"] = value["pinned"]
        return out
    require(kind in ("stroke", "shape") or (kind == "text" and not preview))
    color = value.get("color")
    require(isinstance(color, str) and re.fullmatch(r"#[a-fA-F0-9]{6}", color))
    if kind == "text":
        require(number(value.get("x")) and number(value.get("y")))
        require(text_field(value.get("text"), 2000))
        out = {key: value[key] for key in ("type", "x", "y", "text", "color")}
        if "size" in value and value["size"] is not None:
            require(number(value["size"], 12, 72))
            out["size"] = value["size"]
        return out
    if kind == "shape":
        require(value.get("shape") in ("line", "arrow", "rect", "ellipse"))
        require(all(number(value.get(k)) for k in ("x1", "y1", "x2", "y2")))
        require(number(value.get("width"), 1, 24))
        return {key: value[key] for key in ("type", "shape", "x1", "y1", "x2", "y2", "color", "width")}
    points = value.get("points")
    require(isinstance(points, list) and 1 <= len(points) <= 6000)
    require(all(isinstance(p, list) and len(p) == 2 and all(number(n) for n in p) for p in points))
    require(number(value.get("width"), 1, 40))
    out = {key: value[key] for key in ("type", "points", "color", "width")}
    if "opacity" in value and value["opacity"] is not None:
        require(number(value["opacity"], 0.1, 1.0))
        if value["opacity"] < 1:
            out["opacity"] = value["opacity"]
    return out


def view_box(value):
    require(isinstance(value, dict))
    require(all(number(value.get(k)) for k in ("left", "top", "right", "bottom")))
    require(value["right"] > value["left"] and value["bottom"] > value["top"])
    return {k: value[k] for k in ("left", "top", "right", "bottom")}


def operation(data):
    require(isinstance(data, dict) and is_uuid(data.get("id")))
    kind = data.get("kind")
    require(kind in ("put", "delete", "undo", "redo", "batch"))
    op = {"id": data["id"], "kind": kind}
    if kind == "batch":
        raw_ops = data.get("ops")
        require(isinstance(raw_ops, list) and 1 <= len(raw_ops) <= 1000)
        ops = []
        for item in raw_ops:
            require(isinstance(item, dict))
            sub_kind = item.get("kind")
            require(sub_kind in ("put", "delete"))
            require(is_uuid(item.get("object")))
            require("expected" in item and (item["expected"] is None or is_uuid(item["expected"])))
            sub = {"kind": sub_kind, "object": item["object"], "expected": item["expected"]}
            if sub_kind == "put":
                sub["value"] = board_object(item.get("value"))
            ops.append(sub)
        op["ops"] = ops
    elif kind not in ("undo", "redo"):
        require(is_uuid(data.get("object")))
        require("expected" in data and (data["expected"] is None or is_uuid(data["expected"])))
        op.update(object=data["object"], expected=data["expected"])
        if kind == "put":
            op["value"] = board_object(data.get("value"))
    return op


class App:
    def __init__(self, store, secure=False, send_sms=None, messengers=None):
        self.store = store
        self.secure = secure
        self.school = School(self, send_sms, messengers or Messengers())
        self.self_study = SelfStudy(self)
        self.signal = threading.Condition()
        self.previews = {}
        self.cursors = {}
        self.lasers = {}
        self.follows = {}
        self.connections = {}
        self.departed = {}
        self.live_version = secrets.token_hex(8)
        self.live_seq = 0
        self.resume_secret = secrets.token_bytes(32)
        self.board_generations = {}
        self.board_anchors = {}
        self.attempts = []
        self.login_lock = threading.Lock()
        self.on_board_change = None

    def __call__(self, request, start):
        try:
            status, headers, body = self.route(request)
        except ApiError as error:
            payload = {"error": str(error)}
            if error.code:
                payload["code"] = error.code
            status, headers, body = self.json(payload, error.status)
        start(f"{status} {HTTPStatus(status).phrase}", headers + [
            ("Content-Length", str(len(body))), ("X-Content-Type-Options", "nosniff"),
            ("Referrer-Policy", "no-referrer"),
            ("Content-Security-Policy", "default-src 'self'; img-src 'self' data: blob:; object-src 'none'; base-uri 'none'; frame-ancestors 'none'"),
        ])
        return [body] if isinstance(body, bytes) else body

    @staticmethod
    def json(data, status=200, headers=()):
        return status, [("Content-Type", "application/json; charset=utf-8"), ("Cache-Control", "no-store"), *headers], encode(data).encode()

    @staticmethod
    def body(request, content_types=("application/json",)):
        if request.get("CONTENT_TYPE", "").split(";")[0] not in content_types:
            raise ApiError(415, "Ожидается JSON.")
        length = request.get("CONTENT_LENGTH", "")
        require(length.isascii() and length.isdecimal() and len(length) <= 7)
        if int(length) > 1_600_000:
            raise ApiError(413, "Слишком большой запрос.")
        try:
            data = json.loads(request["wsgi.input"].read(int(length)))
        except (ValueError, RecursionError):
            raise ApiError(400, "Некорректный JSON.") from None
        require(isinstance(data, dict))
        return data

    def cookie(self, token, age, name=SESSION):
        attributes = "; Secure" if self.secure else ""
        return "Set-Cookie", f"{name}={token}; Path=/; Max-Age={age}; HttpOnly; SameSite=Strict{attributes}"

    @staticmethod
    def session_key(request, name=SESSION):
        cookie = SimpleCookie()
        try:
            cookie.load(request.get("HTTP_COOKIE", ""))
        except CookieError:
            return ""
        token = cookie[name].value if name in cookie else ""
        return digest(token) if TOKEN.fullmatch(token) else ""

    def teacher(self, db, request):
        if not db.execute("SELECT 1 FROM sessions WHERE token=? AND expires>?", (self.session_key(request), int(time.time()))).fetchone():
            raise ApiError(401, "Войдите как преподаватель.")
        if request.get("HTTP_AUTHORIZATION") or request.get("HTTP_X_DESK_ROLE") == "student":
            raise ApiError(403, "Это действие доступно преподавателю.")

    def access(self, db, request, board_id):
        board = db.execute("SELECT * FROM boards WHERE id=?", (board_id,)).fetchone()
        root_id = self.store.board_root(db, board_id)
        if board:
            board = dict(board)
            board["root"] = root_id
            if root_id != board_id:
                board["invite"] = db.execute("SELECT invite FROM boards WHERE id=?", (root_id,)).fetchone()["invite"]
        authorization = request.get("HTTP_AUTHORIZATION", "")
        if authorization:
            token = authorization.removeprefix("Bearer ")
            link = None
            if authorization.startswith("Bearer ") and TOKEN.fullmatch(token):
                link = self.store.lookup_guest_link(db, token)
            if link is None:
                raise ApiError(403, "Ссылка ученика больше не действует. Попросите преподавателя прислать новую.", code="link_revoked")
            if not board or link["board"] != root_id:
                raise ApiError(403, "Эта ссылка не даёт доступа к этой доске.", code="scope_denied")
            if link["scope"] == "lesson" and link["lesson"] != board_id:
                raise ApiError(403, "Эта ссылка действует только для выбранного занятия.", code="scope_denied")
            board["access_scope"] = link["scope"]
            board["access_mode"] = link["mode"]
            identity = "guest:" + digest(token)
        elif request.get("HTTP_X_DESK_ROLE") == "student":
            student = self.school.student(db, request)["id"]
            if not board or not db.execute("SELECT 1 FROM board_students WHERE board=? AND student=?",
                                           (root_id, student)).fetchone():
                raise ApiError(403, "Эта доска недоступна вашему аккаунту.")
            board["access_scope"] = "board"
            board["access_mode"] = "edit"
            identity = "student:" + student
        else:
            self.teacher(db, request)
            if not board:
                raise ApiError(404, "Доска не найдена.")
            board["access_scope"] = "board"
            board["access_mode"] = "edit"
            identity = "teacher"
        client = request.get("HTTP_X_DESK_CLIENT")
        require(is_uuid(client))
        return board, identity + ":" + client

    def route(self, request):
        method = request["REQUEST_METHOD"]
        path = request["PATH_INFO"]
        if method == "GET" and path == "/health":
            with self.store.connect() as db:
                db.execute("SELECT 1 FROM settings LIMIT 1").fetchone()
            return self.json({"status": "ok"})
        if not path.startswith("/api/"):
            return self.static(method, path)
        if method == "POST":
            origin = request.get("HTTP_ORIGIN")
            scheme = "https" if self.secure else request["wsgi.url_scheme"]
            if request.get("HTTP_SEC_FETCH_SITE") == "cross-site" or (
                origin and origin != f"{scheme}://{request.get('HTTP_HOST', '')}"
            ):
                raise ApiError(403, "Запрос с другого сайта отклонён.")
        if path == "/api/teacher/self-study" or path.startswith("/api/teacher/self-study/"):
            return self.self_study.route(request, method, path)
        if path == "/api/teacher/schedule" or path.startswith("/api/teacher/schedule/"):
            return self.school.schedule_route(request, method, path)
        if path == "/api/teacher/course" and method == "POST":
            with self.store.connect() as db:
                self.teacher(db, request)
                return self.json(update_course(db, self.body(request)))
        if method == "GET" and path in ("/api/teacher/plan.pdf", "/api/teacher/math-ml.ipynb"):
            with self.store.connect() as db:
                self.teacher(db, request)
            name = path.rsplit("/", 1)[1]
            headers = [("Cache-Control", "private, no-store")]
            if name.endswith(".pdf"):
                headers.append(("Content-Type", "application/pdf"))
            else:
                headers.extend([("Content-Type", "application/x-ipynb+json"),
                                ("Content-Disposition", 'attachment; filename="math-ml.ipynb"')])
            return 200, headers, (MATERIALS / name).read_bytes()
        if path == "/api/student" or path == "/api/students" or path.startswith(("/api/student/", "/api/students/")):
            return self.school.route(request, method, path)
        if path == "/api/login" and method == "POST":
            payload = self.body(request)
            password = payload.get("password")
            require(text_field(password, 256))
            with self.login_lock, self.store.connect() as db:
                now = time.monotonic()
                self.attempts = [moment for moment in self.attempts if now - moment < 60]
                if len(self.attempts) >= 10:
                    raise ApiError(429, "Слишком много попыток. Попробуйте через минуту.")
                token = self.store.login(db, password)
                if not token:
                    self.attempts.append(now)
                    raise ApiError(401, "Неверный пароль.")
                self.attempts.clear()
            return self.json({}, headers=[self.cookie(token, SESSION_AGE)])
        if path == "/api/logout" and method == "POST":
            self.body(request)
            with self.store.connect() as db:
                db.execute("DELETE FROM sessions WHERE token=?", (self.session_key(request),))
            return self.json({}, headers=[self.cookie("", 0)])
        if path == "/api/boards" and method in ("GET", "POST"):
            with self.store.connect() as db:
                self.teacher(db, request)
                if method == "GET":
                    rows = db.execute("""SELECT b.id,b.title,b.updated FROM boards b
                                      WHERE NOT EXISTS (SELECT 1 FROM lessons l WHERE l.id=b.id AND l.board!=b.id)
                                      ORDER BY b.updated DESC,b.id""")
                    return self.json({"boards": [dict(row) for row in rows]})
                title = self.title(self.body(request))
                board = str(uuid.uuid4())
                db.execute("INSERT INTO boards VALUES (?,?,?,?)", (board, title, secrets.token_urlsafe(32), int(time.time() * 1000)))
                return self.json({"id": board}, 201)
        asset_route = re.fullmatch(r"/api/boards/([^/]+)/assets(?:/([a-f0-9]{64}))?", path)
        if asset_route and is_uuid(asset_route[1]):
            if (method == "POST" and asset_route[2] is None) or (method == "GET" and asset_route[2]):
                return self.asset(request, *asset_route.groups(), write=method == "POST")
        match = re.fullmatch(r"/api/boards/([^/]+)(?:/([^/]+))?", path)
        if not match or not is_uuid(match[1]):
            raise ApiError(404, "Страница не найдена.")
        board_id, action = match.groups()
        if method in ("GET", "POST") and action in ("assignment", "notes", "homework", "lessons"):
            return self.school.board(request, method, board_id, action)
        if method == "POST" and action == "homework-with-file":
            return self.school.files.save_assignment(request, board_id)
        if method == "GET" and action == "sync":
            return self.sync(request, board_id)
        if method == "GET" and action == "invite":
            return self.get_invites(request, board_id)
        if method == "POST" and action == "leave":
            return self.leave(request, board_id)
        if method == "POST" and action in ("name", "grid", "invite", "delete", "operation", "preview", "presence"):
            return self.change(request, board_id, action)
        raise ApiError(404, "Страница не найдена.")

    def get_invites(self, request, board_id):
        with self.store.connect() as db:
            db.execute("BEGIN")
            board, actor = self.access(db, request, board_id)
            if not actor.startswith("teacher:"):
                raise ApiError(403, "Это действие доступно преподавателю.")
            return self.json({"root": board["root"], "links": self.store.list_guest_links(db, board["root"])})

    def asset(self, request, board_id, asset, write):
        with self.store.connect() as db:
            db.execute("BEGIN IMMEDIATE" if write else "BEGIN")
            board, _ = self.access(db, request, board_id)
            if write:
                if board["access_mode"] != "edit":
                    raise ApiError(403, "Эта ссылка открыта только для просмотра.", code="read_only")
                length = request.get("CONTENT_LENGTH", "")
                require(length.isascii() and length.isdecimal() and len(length) <= 7
                        and 0 < int(length) <= MAX_IMAGE_BYTES, "Изображение превышает допустимый размер.")
                mime = request.get("CONTENT_TYPE", "").split(";", 1)[0].strip().lower()
                data = request["wsgi.input"].read(int(length))
                return self.json({"asset": save_image(db, board_id, mime, data)}, 201)
            row = db.execute("SELECT mime,data FROM board_assets WHERE board=? AND id=?", (board_id, asset)).fetchone()
            if row is None:
                raise ApiError(404, "Изображение не найдено.")
            headers = [("Content-Type", row["mime"]), ("Cache-Control", "private, no-cache"), ("ETag", f'"{asset}"')]
            if request.get("HTTP_IF_NONE_MATCH") == f'"{asset}"':
                return 304, headers, b""
            return 200, headers, row["data"]

    @staticmethod
    def title(payload):
        title = payload.get("title")
        require(text_field(title, 100), "Название должно содержать от 1 до 100 символов.")
        return title.strip()

    def change(self, request, board_id, action):
        return self.json(self.apply_change(request, board_id, action, self.body(request)))

    def apply_change(self, request, board_id, action, payload, connection=None, connection_actor=None):
        with self.signal:
            family = [board_id]
            invalidated_digests = ()
            deleted_family = None
            bump_live = False
            with self.store.connect() as db:
                db.execute("BEGIN IMMEDIATE" if action not in ("preview", "presence") or "save_view" in payload else "BEGIN")
                board, actor = self.access(db, request, board_id)
                if action in ("name", "grid", "invite", "delete") and not actor.startswith("teacher:"):
                    raise ApiError(403, "Это действие доступно преподавателю.")
                if action in ("operation", "preview") and board["access_mode"] != "edit":
                    raise ApiError(403, "Эта ссылка открыта только для просмотра.", code="read_only")
                if action == "presence" and ("follow" in payload or "save_view" in payload) and not actor.startswith("teacher:"):
                    raise ApiError(403, "Это действие доступно преподавателю.")
                result = {}
                now = time.monotonic()
                if connection:
                    # Replayed operations can have a different client ID than the socket.
                    self.refresh_socket(board_id, connection_actor, connection, now)
                key = (board_id, self.live_actor(actor, connection))
                if action == "name":
                    db.execute("UPDATE boards SET title=?,updated=? WHERE id=?",
                               (self.title(payload), int(time.time() * 1000), board_id))
                elif action == "grid":
                    mode = payload.get("grid")
                    require(mode in ("dots", "grid", "lines", "blank"))
                    self.store.set_grid(db, board_id, mode)
                    bump_live = True
                    result["grid"] = mode
                elif action == "delete":
                    family = self.store.board_family(db, board_id)
                    self.store.delete_board(db, board_id)
                    deleted_family = family
                elif action == "invite":
                    invite_action = payload.get("action")
                    require(invite_action in (None, "create", "rotate", "revoke"))
                    root_id = board["root"]
                    if invite_action is None:
                        require(len(payload) == 0)
                        invite_action = "rotate"
                        link_id = DEFAULT_LINK_ID
                    else:
                        link_id = payload.get("id", DEFAULT_LINK_ID if invite_action == "rotate" else None)
                    if invite_action == "create":
                        scope = payload.get("scope", "board")
                        mode = payload.get("mode", "edit")
                        lesson = payload.get("lesson")
                        require(scope in ("board", "lesson") and mode in ("edit", "view"))
                        if scope == "board":
                            require(lesson is None)
                        else:
                            require(is_uuid(lesson))
                        try:
                            created = self.store.create_guest_link(db, root_id, scope, lesson, mode)
                        except ValueError as error:
                            raise ApiError(400, str(error)) from None
                        result = {"link": created, "links": self.store.list_guest_links(db, root_id)}
                    elif invite_action == "rotate":
                        require(link_id == DEFAULT_LINK_ID or is_uuid(link_id))
                        rotated, invalidated_digests = self.store.rotate_guest_link(db, root_id, link_id)
                        if rotated is None:
                            raise ApiError(404, "Ссылка не найдена.")
                        family = self.store.board_family(db, root_id)
                        result = {"link": rotated, "links": self.store.list_guest_links(db, root_id)}
                        if link_id == DEFAULT_LINK_ID:
                            result["invite"] = rotated["token"]
                        bump_live = True
                    else:
                        require(link_id == DEFAULT_LINK_ID or is_uuid(link_id))
                        replacement, invalidated_digests = self.store.revoke_guest_link(db, root_id, link_id)
                        if not invalidated_digests:
                            raise ApiError(404, "Ссылка не найдена.")
                        family = self.store.board_family(db, root_id)
                        result = {"links": self.store.list_guest_links(db, root_id)}
                        if replacement is not None:
                            result["link"] = replacement
                            result["invite"] = replacement["token"]
                        bump_live = True
                elif action == "operation":
                    op = operation(payload)
                    for sub in op.get("ops", [op]):
                        if sub.get("value"):
                            sub["value"] = canonical_image(db, board_id, sub["value"])
                    result = self.store.apply(db, board_id, actor, op)
                    live_actor = self.live_actor(connection_actor or actor, connection)
                    removed_preview = False
                    for sub in op.get("ops", [op]):
                        object_id = sub.get("object")
                        if not object_id:
                            continue
                        if self.previews.pop((board_id, live_actor, object_id), None) is not None:
                            removed_preview = True
                        if result.get("status") == "applied":
                            for pkey in [k for k in self.previews if k[0] == board_id and k[2] == object_id]:
                                del self.previews[pkey]
                                removed_preview = True
                    if removed_preview:
                        bump_live = True
                    for pkey, preview_item in self.previews.items():
                        if pkey[0] == board_id and pkey[1] == live_actor:
                            preview_item["until"] = max(preview_item["until"], now + PREVIEW_WINDOW)
                    self._sync_board_generation(db, board_id)
                elif action == "presence":
                    role = "teacher" if actor.startswith("teacher:") else "guest"
                    has_cursor = "cursor" in payload
                    cursor_pt = payload.get("cursor")
                    if has_cursor and cursor_pt is not None:
                        require(isinstance(cursor_pt, list) and len(cursor_pt) == 2 and all(number(n) for n in cursor_pt))
                    has_laser = "laser" in payload
                    laser_pts = payload.get("laser")
                    if has_laser and laser_pts is not None:
                        require(isinstance(laser_pts, list) and 1 <= len(laser_pts) <= 200)
                        require(all(isinstance(p, list) and len(p) == 2 and all(number(n) for n in p) for p in laser_pts))
                    follow_box = follow_id = None
                    if "follow" in payload:
                        follow_box = view_box(payload["follow"])
                        follow_id = payload["follow"].get("id")
                        require(is_uuid(follow_id))
                    saved_box = view_box(payload["save_view"]) if "save_view" in payload else None
                    if follow_box is not None:
                        self.store.set_view(db, board_id, follow_box)
                    if saved_box is not None:
                        self.store.set_view(db, board_id, saved_box)
                    if has_cursor:
                        if cursor_pt is None:
                            self.cursors.pop(key, None)
                        else:
                            self.cursors[key] = {"role": role, "point": cursor_pt, "until": now + LIVE_WINDOW}
                        bump_live = True
                    if has_laser:
                        if laser_pts is None:
                            self.lasers.pop(key, None)
                        else:
                            self.lasers[key] = {"role": role, "points": laser_pts, "until": now + LASER_WINDOW}
                        bump_live = True
                    if follow_box is not None:
                        self.follows[board_id] = {"id": follow_id, **follow_box, "until": now + FOLLOW_WINDOW}
                        bump_live = True
                else:
                    result = self.update_preview(db, key, payload, now)
            if deleted_family is not None:
                for bucket in (self.previews, self.cursors, self.lasers, self.connections):
                    for entry in [entry for entry in bucket if entry[0] in deleted_family]:
                        del bucket[entry]
                for member in deleted_family:
                    self.follows.pop(member, None)
                self.rotate_board_generation(*deleted_family)
                bump_live = True
            elif invalidated_digests:
                prefixes = tuple(f"guest:{d}:" for d in invalidated_digests)
                self._purge_actors(family, lambda actor_id: actor_id.startswith(prefixes))
                bump_live = True
            if bump_live:
                self.live_seq += 1
            for member in family:
                self.notify_board(member)
        return result

    @staticmethod
    def live_actor(actor, connection):
        return f"{actor}:{connection}" if connection else actor

    def notify_board(self, board_id):
        self.signal.notify_all()
        if self.on_board_change:
            self.on_board_change(board_id)

    def update_preview(self, db, key, payload, now):
        object_id = payload.get("id")
        require(is_uuid(object_id))
        pkey = (key[0], key[1], object_id)
        previous = self.previews.get(pkey)
        if "offset" in payload:
            offset, points = payload["offset"], payload.get("points")
            require(type(offset) is int and 1 <= offset < 6000)
            require(isinstance(points, list) and 1 <= len(points) <= 6000 - offset)
            require(all(isinstance(p, list) and len(p) == 2 and all(number(n) for n in p) for p in points))
            if (not previous or previous["until"] <= now
                    or previous["value"]["type"] != "stroke" or len(previous["value"]["points"]) != offset):
                return {"preview_reset": object_id}
            value = {**previous["value"], "points": previous["value"]["points"] + points}
            self.previews[pkey] = {**previous, "value": value, "until": now + PREVIEW_WINDOW}
        else:
            item = payload.get("item", payload.get("stroke"))
            if item is None:
                self.previews.pop(pkey, None)
            else:
                value = board_object(item, preview=True)
                if not db.execute("SELECT 1 FROM objects WHERE board=? AND id=?", (key[0], object_id)).fetchone():
                    if pkey not in self.previews:
                        actor_keys = [k for k in self.previews if k[0] == key[0] and k[1] == key[1]]
                        while len(actor_keys) >= MAX_PREVIEWS_PER_ACTOR:
                            del self.previews[actor_keys.pop(0)]
                    self.previews[pkey] = {
                        "id": object_id, "value": value, "until": now + PREVIEW_WINDOW, "revision": self.live_seq + 1,
                    }
        self.live_seq += 1
        return {}

    @staticmethod
    def connection_id(request):
        connection = request.get("HTTP_X_DESK_CONNECTION", "")
        require(not connection or is_uuid(connection))
        return connection

    def leave(self, request, board_id):
        data = self.body(request, ("text/plain", "application/json"))
        client, connection, role = data.get("client"), data.get("connection"), data.get("role")
        require(is_uuid(client) and is_uuid(connection) and role in ("teacher", "student", "guest"))
        authorization = ""
        if role == "guest":
            token = data.get("invite")
            require(isinstance(token, str) and TOKEN.fullmatch(token))
            authorization = "Bearer " + token
        credentials = {
            **request, "HTTP_AUTHORIZATION": authorization, "HTTP_X_DESK_CLIENT": client, "HTTP_X_DESK_ROLE": role,
        }
        with self.signal, self.store.connect() as db:
            _, actor = self.access(db, credentials, board_id)
            now = time.monotonic()
            self.prune_ephemeral(now)
            key = (board_id, actor, connection)
            # A sync already in transit can arrive after this request.
            self.departed[key] = now + PARTICIPANT_WINDOW
            if self.connections.pop(key, None) is not None:
                self.live_seq += 1
                self.notify_board(board_id)
        return self.json({})

    def sync(self, request, board_id):
        connection = self.connection_id(request)
        query = parse_qs(request.get("QUERY_STRING", ""))
        after = query.get("after", [None])[0]
        live = query.get("live", [""])[0]
        require(after is None or (after.isascii() and after.isdecimal() and len(after) <= 18))
        after = int(after) if after is not None else None
        deadline = time.monotonic() + 2.5
        heartbeat = True
        with self.signal:
            while True:
                now = time.monotonic()
                self.prune_ephemeral(now)
                with self.store.connect() as db:
                    db.execute("BEGIN")
                    board, actor = self.access(db, request, board_id)
                    if heartbeat:
                        key = (board_id, actor, connection)
                        if key not in self.departed:
                            if key not in self.connections:
                                self.live_seq += 1
                                self.notify_board(board_id)
                            self.connections[key] = now + PARTICIPANT_WINDOW
                        heartbeat = False
                    version = f"{self.live_version}.{self.live_seq}"
                    cursor = after if live.startswith(self.live_version + ".") else None
                    result, _ = self.committed_state(db, board_id, cursor)
                    if "objects" in result or result["events"] or version != live or now >= deadline:
                        result.update(self.live_state(db, board, actor))
                        return self.json(result)
                self.signal.wait(min(deadline - now, 0.8))

    def rotate_board_generation(self, *board_ids):
        for board_id in board_ids:
            self.board_generations[board_id] = self.board_generations.get(board_id, 0) + 1
            self.board_anchors.pop(board_id, None)

    def _sync_board_generation(self, db, board_id):
        first = db.execute("SELECT seq, id FROM operations WHERE board=? ORDER BY seq ASC LIMIT 1", (board_id,)).fetchone()
        last = db.execute("SELECT seq, id FROM operations WHERE board=? ORDER BY seq DESC LIMIT 1", (board_id,)).fetchone()
        curr = (first["seq"], first["id"], last["seq"], last["id"]) if first and last else None
        prev = self.board_anchors.get(board_id)
        if prev is not None:
            if curr is None:
                self.rotate_board_generation(board_id)
            else:
                prev_first_seq, prev_first_id, prev_last_seq, prev_last_id = prev
                if (
                    curr[0] != prev_first_seq
                    or curr[1] != prev_first_id
                    or curr[2] < prev_last_seq
                    or (curr[2] == prev_last_seq and curr[3] != prev_last_id)
                    or (curr[2] > prev_last_seq and self._cursor_origin(db, board_id, prev_last_seq) != prev_last_id)
                ):
                    self.rotate_board_generation(board_id)
        if curr is not None:
            self.board_anchors[board_id] = curr
        return curr[2] if curr is not None else 0

    def resume_token(self, board_id, cursor, origin):
        generation = self.board_generations.get(board_id, 0)
        payload = f"{self.live_version}:{board_id}:{generation}:{cursor}:{origin}".encode()
        return hmac.new(self.resume_secret, payload, "sha256").hexdigest()

    @staticmethod
    def _cursor_origin(db, board_id, cursor):
        if cursor == 0:
            return ""
        row = db.execute("SELECT id FROM operations WHERE board=? AND seq=?", (board_id, cursor)).fetchone()
        return row["id"] if row else None

    def committed_state(self, db, board_id, after, head=None):
        if head is None:
            head = db.execute("SELECT COALESCE(MAX(seq),0) FROM operations WHERE board=?", (board_id,)).fetchone()[0]
        if after is None or after > head:
            result = {"objects": self.store.snapshot(db, board_id), "cursor": head}
            saved_view = self.store.get_view(db, board_id)
            if saved_view:
                result["view"] = saved_view
        else:
            rows = db.execute(
                "SELECT * FROM operations WHERE board=? AND seq>? ORDER BY seq LIMIT ?",
                (board_id, after, EVENT_BATCH),
            ).fetchall()
            result = {"events": [self.store.result(row) for row in rows], "cursor": rows[-1]["seq"] if rows else after}
        return result, head

    def live_state(self, db, board, actor, connection=None):
        board_id = board["id"]
        own = {actor, self.live_actor(actor, connection)}
        def visible(bucket):
            return [item for (bid, author), item in bucket.items() if bid == board_id and author not in own]

        previews = []
        for (bid, author, _), item in self.previews.items():
            if bid != board_id or author in own:
                continue
            preview = {"id": item["id"], "value": item["value"]}
            if connection:
                preview["revision"] = item["revision"]
            previews.append(preview)
        result = {
            "schema": 1, "title": board["title"],
            "root": board["id"] if board.get("access_scope") == "lesson" else board["root"],
            "grid": self.store.get_grid(db, board_id),
            "live": f"{self.live_version}.{self.live_seq}",
            "participants": sum(key[0] == board_id for key in self.connections),
            "previews": previews,
            "cursors": [
                {**({"id": digest(author)[:16]} if connection else {}), "role": item["role"], "point": item["point"]}
                for (bid, author), item in self.cursors.items() if bid == board_id and author not in own
            ],
            "lasers": [{"role": item["role"], "points": item["points"]} for item in visible(self.lasers)],
        }
        follow = self.follows.get(board_id)
        if follow and not actor.startswith("teacher:"):
            result["follow"] = {k: follow[k] for k in ("id", "left", "top", "right", "bottom")}
        if actor.startswith("teacher:"):
            result["invite"] = board["invite"]
        elif actor.startswith("student:"):
            result["student"] = actor.split(":")[1]
        elif actor.startswith("guest:"):
            result["scope"] = board["access_scope"]
            result["mode"] = board["access_mode"]
        return result

    def socket_join(self, request, board_id, connection):
        with self.signal, self.store.connect() as db:
            _, actor = self.access(db, request, board_id)
            self.connections[board_id, actor, connection] = time.monotonic() + PARTICIPANT_WINDOW
            self.live_seq += 1
            self.notify_board(board_id)
            return actor

    def socket_ping(self, request, board_id, connection):
        with self.signal, self.store.connect() as db:
            _, actor = self.access(db, request, board_id)
            self.refresh_socket(board_id, actor, connection, time.monotonic())

    def refresh_socket(self, board_id, actor, connection, now):
        key = (board_id, actor, connection)
        if key not in self.connections:
            raise ApiError(408, "Соединение устарело.")
        self.connections[key] = now + PARTICIPANT_WINDOW

    def socket_state(self, request, board_id, connection, after, resume=None, generation=None):
        with self.signal, self.store.connect() as db:
            db.execute("BEGIN")
            board, actor = self.access(db, request, board_id)
            if (board_id, actor, connection) not in self.connections:
                raise ApiError(408, "Соединение устарело.")
            head = self._sync_board_generation(db, board_id)
            current_generation = self.board_generations.get(board_id, 0)
            if after is not None:
                if generation != current_generation:
                    after = None
            elif resume is not None:
                requested_cursor, requested_token = resume
                if (
                    type(requested_cursor) is int
                    and 0 <= requested_cursor <= head
                    and type(requested_token) is str
                    and RESUME_TOKEN.fullmatch(requested_token)
                ):
                    origin = self._cursor_origin(db, board_id, requested_cursor)
                    if origin is not None and hmac.compare_digest(
                        self.resume_token(board_id, requested_cursor, origin), requested_token,
                    ):
                        after = requested_cursor
            state, head = self.committed_state(db, board_id, after, head=head)
            cursor = state["cursor"]
            origin = self._cursor_origin(db, board_id, cursor)
            state["resume"] = self.resume_token(board_id, cursor, origin if origin is not None else "")
            state.update(self.live_state(db, board, actor, connection))
            return state, cursor < head, current_generation

    def socket_leave(self, board_id, actor, connection):
        with self.signal:
            live = self.live_actor(actor, connection)
            key = (board_id, live)
            for pkey in [k for k in self.previews if k[0] == board_id and k[1] == live]:
                del self.previews[pkey]
            for bucket in (self.cursors, self.lasers):
                bucket.pop(key, None)
            self.connections.pop((board_id, actor, connection), None)
            self.live_seq += 1
            self.notify_board(board_id)

    def expire(self):
        with self.signal:
            self.prune_ephemeral(time.monotonic())

    def _purge_actors(self, boards, drop):
        board_set = set(boards)
        changed = False
        for bucket in (self.previews, self.cursors, self.lasers):
            for key in [k for k in bucket if k[0] in board_set and drop(k[1])]:
                del bucket[key]
                changed = True
        for key in [k for k in self.connections if k[0] in board_set and drop(k[1])]:
            del self.connections[key]
            changed = True
        return changed

    def evict_family(self, boards, *, evict_students=False, keep_student=None, guest_digests=()):
        if not boards:
            return
        keep_prefix = f"student:{keep_student}:" if keep_student else None
        guest_prefixes = tuple(f"guest:{d}:" for d in guest_digests)

        def drop(actor):
            if evict_students and actor.startswith("student:") and (keep_prefix is None or not actor.startswith(keep_prefix)):
                return True
            return bool(guest_prefixes and actor.startswith(guest_prefixes))

        with self.signal:
            if self._purge_actors(boards, drop) or guest_prefixes:
                self.live_seq += 1
            for board_id in boards:
                self.notify_board(board_id)

    def evict_students(self, board_id, keep_student=None):
        self.evict_family([board_id], evict_students=True, keep_student=keep_student)

    def prune_ephemeral(self, now):
        boards = set()
        for bucket in (self.previews, self.cursors, self.lasers):
            for key in [key for key, item in bucket.items() if item["until"] <= now]:
                del bucket[key]
                boards.add(key[0])
        for board in [board for board, item in self.follows.items() if item["until"] <= now]:
            del self.follows[board]
            boards.add(board)
        for key in [key for key, expiry in self.connections.items() if expiry <= now]:
            del self.connections[key]
            boards.add(key[0])
        for key in [key for key, expiry in self.departed.items() if expiry <= now]:
            del self.departed[key]
        if boards:
            self.live_seq += 1
            for board in boards:
                self.notify_board(board)

    @staticmethod
    def static(method, path):
        files = {
            "/": ("index.html", "text/html"),
            "/style.css": ("style.css", "text/css"),
            "/app.js": ("app.js", "text/javascript"),
            "/canvas.js": ("canvas.js", "text/javascript"),
            "/storage.js": ("storage.js", "text/javascript"),
            "/homework-files.js": ("homework-files.js", "text/javascript"),
            "/pdf-notes.js": ("pdf-notes.js", "text/javascript"),
            "/pdf-preview.js": ("pdf-preview.js", "text/javascript"),
            "/learning.js": ("learning.js", "text/javascript"),
            "/plan.js": ("plan.js", "text/javascript"),
            "/school.js": ("school.js", "text/javascript"),
            "/self-study.js": ("self-study.js", "text/javascript"),
            "/socket.js": ("socket.js", "text/javascript"),
            "/sw.js": ("sw.js", "text/javascript"),
        }
        if method == "GET" and re.fullmatch(
            r"/pdfjs-6\.5\.438/(?:pdf(?:\.worker)?\.min\.mjs|"
            r"cmaps/[\w-]+\.bcmap|standard_fonts/[\w-]+\.(?:pfb|ttf)|"
            r"decoders/(?:openjpeg|jbig2)_nowasm_fallback\.js)", path,
        ):
            pdf_asset = STATIC / path.lstrip("/")
            if pdf_asset.is_file():
                mime = "text/javascript" if pdf_asset.suffix in (".mjs", ".js") else "application/octet-stream"
                return 200, [("Content-Type", mime), ("Cache-Control", "public, max-age=31536000, immutable")], pdf_asset.read_bytes()
        if method == "GET" and (
            path in files or path in ("/teacher", "/students", "/student", "/student/register")
            or re.fullmatch(r"/(?:board|join|student/board)/[a-f0-9-]{36}", path)
        ):
            name, mime = files.get(path, files["/"])
            return 200, [("Content-Type", mime + "; charset=utf-8"), ("Cache-Control", "no-cache")], (STATIC / name).read_bytes()
        raise ApiError(404, "Страница не найдена.")


def create_app():
    secure = os.environ.get("DESK_SECURE") == "1"
    store = Store(os.environ.get("DESK_DB", "data/desk.sqlite3"), os.environ.get("DESK_PASSWORD"))
    return App(store, secure, SmsRu.configured(), Messengers.configured())
