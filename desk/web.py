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

from .store import Store, digest, encode


STATIC = Path(__file__).with_name("static")
UUID = re.compile(r"[a-f0-9]{8}(?:-[a-f0-9]{4}){3}-[a-f0-9]{12}")
TOKEN = re.compile(r"[A-Za-z0-9_-]{43}")
IMAGE_SRC = re.compile(r"data:image/(?:png|jpeg|webp);base64,[A-Za-z0-9+/=]+")
SESSION = "desk_session"
LIVE_WINDOW = 3
LASER_WINDOW = 2
FOLLOW_WINDOW = 15
SESSION_AGE = 30 * 86400


class ApiError(Exception):
    def __init__(self, status, message):
        super().__init__(message)
        self.status = status


def require(condition, message="Проверьте данные запроса."):
    if not condition:
        raise ApiError(400, message)


def is_uuid(value):
    return isinstance(value, str) and UUID.fullmatch(value) is not None


def number(value, lower=-1e7, upper=1e7):
    return type(value) in (float, int) and lower <= value <= upper


def text_field(value, limit):
    return (isinstance(value, str) and 0 < len(value.strip()) <= limit
            and len(value) <= limit and not any(0xD800 <= ord(char) <= 0xDFFF for char in value))


def board_object(value, preview=False):
    require(isinstance(value, dict))
    kind = value.get("type")
    if kind == "image":
        require(not preview)
        require(number(value.get("x")) and number(value.get("y")))
        require(number(value.get("w"), 1, 20000) and number(value.get("h"), 1, 20000))
        src = value.get("src")
        require(isinstance(src, str) and len(src) <= 1_200_000 and IMAGE_SRC.fullmatch(src) is not None)
        return {key: value[key] for key in ("type", "x", "y", "w", "h", "src")}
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
        require(isinstance(raw_ops, list) and 1 <= len(raw_ops) <= 200)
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
    def __init__(self, store, secure=False):
        self.store = store
        self.secure = secure
        self.signal = threading.Condition()
        self.previews = {}
        self.cursors = {}
        self.lasers = {}
        self.follows = {}
        self.live_version = secrets.token_hex(8)
        self.live_seq = 0
        self.attempts = []
        self.login_lock = threading.Lock()

    def __call__(self, request, start):
        try:
            status, headers, body = self.route(request)
        except ApiError as error:
            status, headers, body = self.json({"error": str(error)}, error.status)
        start(f"{status} {HTTPStatus(status).phrase}", headers + [
            ("Content-Length", str(len(body))), ("X-Content-Type-Options", "nosniff"),
            ("Referrer-Policy", "no-referrer"),
            ("Content-Security-Policy", "default-src 'self'; img-src 'self' data: blob:; object-src 'none'; base-uri 'none'; frame-ancestors 'none'"),
        ])
        return [body]

    @staticmethod
    def json(data, status=200, headers=()):
        return status, [("Content-Type", "application/json; charset=utf-8"), ("Cache-Control", "no-store"), *headers], encode(data).encode()

    @staticmethod
    def body(request):
        if request.get("CONTENT_TYPE", "").split(";")[0] != "application/json":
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

    def cookie(self, token, age):
        attributes = "; Secure" if self.secure else ""
        return "Set-Cookie", f"{SESSION}={token}; Path=/; Max-Age={age}; HttpOnly; SameSite=Strict{attributes}"

    @staticmethod
    def session_key(request):
        cookie = SimpleCookie()
        try:
            cookie.load(request.get("HTTP_COOKIE", ""))
        except CookieError:
            return ""
        token = cookie[SESSION].value if SESSION in cookie else ""
        return digest(token) if TOKEN.fullmatch(token) else ""

    def teacher(self, db, request):
        if not db.execute("SELECT 1 FROM sessions WHERE token=? AND expires>?", (self.session_key(request), int(time.time()))).fetchone():
            raise ApiError(401, "Войдите как преподаватель.")

    def access(self, db, request, board_id):
        board = db.execute("SELECT * FROM boards WHERE id=?", (board_id,)).fetchone()
        authorization = request.get("HTTP_AUTHORIZATION", "")
        if authorization:
            token = authorization.removeprefix("Bearer ")
            if not (authorization.startswith("Bearer ") and TOKEN.fullmatch(token) and board
                    and hmac.compare_digest(board["invite"], token)):
                raise ApiError(403, "Ссылка ученика больше не действует. Попросите преподавателя прислать новую.")
            identity = "guest:" + digest(token)
        else:
            self.teacher(db, request)
            if not board:
                raise ApiError(404, "Доска не найдена.")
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
                    rows = db.execute("SELECT id,title,updated FROM boards ORDER BY updated DESC,id")
                    return self.json({"boards": [dict(row) for row in rows]})
                title = self.title(self.body(request))
                board = str(uuid.uuid4())
                db.execute("INSERT INTO boards VALUES (?,?,?,?)", (board, title, secrets.token_urlsafe(32), int(time.time() * 1000)))
                return self.json({"id": board}, 201)
        match = re.fullmatch(r"/api/boards/([^/]+)(?:/([^/]+))?", path)
        if not match or not is_uuid(match[1]):
            raise ApiError(404, "Страница не найдена.")
        board_id, action = match.groups()
        if method == "GET" and action == "sync":
            return self.sync(request, board_id)
        if method == "POST" and action in ("name", "grid", "invite", "delete", "operation", "preview", "presence"):
            return self.change(request, board_id, action)
        raise ApiError(404, "Страница не найдена.")

    @staticmethod
    def title(payload):
        title = payload.get("title")
        require(text_field(title, 100), "Название должно содержать от 1 до 100 символов.")
        return title.strip()

    def change(self, request, board_id, action):
        payload = self.body(request)
        with self.signal:
            with self.store.connect() as db:
                db.execute("BEGIN IMMEDIATE" if action not in ("preview", "presence") or "save_view" in payload else "BEGIN")
                board, actor = self.access(db, request, board_id)
                if action in ("name", "grid", "invite", "delete") and actor.startswith("guest:"):
                    raise ApiError(403, "Это действие доступно преподавателю.")
                result = {}
                now = time.monotonic()
                if action == "name":
                    db.execute("UPDATE boards SET title=?,updated=? WHERE id=?",
                               (self.title(payload), int(time.time() * 1000), board_id))
                elif action == "grid":
                    mode = payload.get("grid")
                    require(mode in ("dots", "grid", "lines", "blank"))
                    self.store.set_grid(db, board_id, mode)
                    self.live_seq += 1
                    result["grid"] = mode
                elif action == "delete":
                    self.store.delete_board(db, board_id)
                    self.previews = {k: v for k, v in self.previews.items() if k[0] != board_id}
                    self.cursors = {k: v for k, v in self.cursors.items() if k[0] != board_id}
                    self.lasers = {k: v for k, v in self.lasers.items() if k[0] != board_id}
                    self.follows.pop(board_id, None)
                    self.live_seq += 1
                elif action == "invite":
                    db.execute("UPDATE boards SET invite=? WHERE id=?", (secrets.token_urlsafe(32), board_id))
                    self.previews = {key: item for key, item in self.previews.items()
                                     if key[0] != board_id or not key[1].startswith("guest:")}
                    self.cursors = {key: item for key, item in self.cursors.items()
                                    if key[0] != board_id or not key[1].startswith("guest:")}
                    self.lasers = {key: item for key, item in self.lasers.items()
                                   if key[0] != board_id or not key[1].startswith("guest:")}
                    self.live_seq += 1
                elif action == "operation":
                    op = operation(payload)
                    result = self.store.apply(db, board_id, actor, op)
                    key = (board_id, actor)
                    preview = self.previews.get(key)
                    if preview and preview["id"] == op.get("object"):
                        del self.previews[key]
                        self.live_seq += 1
                elif action == "presence":
                    key = (board_id, actor)
                    role = "teacher" if actor.startswith("teacher:") else "guest"
                    if "cursor" in payload:
                        pt = payload["cursor"]
                        if pt is None:
                            self.cursors.pop(key, None)
                        else:
                            require(isinstance(pt, list) and len(pt) == 2 and all(number(n) for n in pt))
                            self.cursors[key] = {"role": role, "point": pt, "until": now + LIVE_WINDOW}
                        self.live_seq += 1
                    if "laser" in payload:
                        pts = payload["laser"]
                        if pts is None:
                            self.lasers.pop(key, None)
                        else:
                            require(isinstance(pts, list) and 1 <= len(pts) <= 200)
                            require(all(isinstance(p, list) and len(p) == 2 and all(number(n) for n in p) for p in pts))
                            self.lasers[key] = {"role": role, "points": pts, "until": now + LASER_WINDOW}
                        self.live_seq += 1
                    if "follow" in payload:
                        if actor.startswith("guest:"):
                            raise ApiError(403, "Это действие доступно преподавателю.")
                        box = view_box(payload["follow"])
                        fid = payload["follow"].get("id")
                        require(is_uuid(fid))
                        self.follows[board_id] = {"id": fid, **box, "until": now + FOLLOW_WINDOW}
                        self.store.set_view(db, board_id, box)
                        self.live_seq += 1
                    if "save_view" in payload:
                        if not actor.startswith("guest:"):
                            self.store.set_view(db, board_id, view_box(payload["save_view"]))
                else:
                    stroke = payload.get("item") if "item" in payload else payload.get("stroke")
                    object_id = payload.get("id")
                    require(is_uuid(object_id))
                    value = board_object(stroke, preview=True) if stroke is not None else None
                    key = (board_id, actor)
                    if value is None:
                        if self.previews.get(key, {}).get("id") == object_id:
                            self.previews.pop(key)
                    elif not db.execute("SELECT 1 FROM objects WHERE board=? AND id=?", (board_id, object_id)).fetchone():
                        self.previews[key] = {"id": object_id, "value": value, "until": now + LIVE_WINDOW}
                    self.live_seq += 1
                if action == "invite":
                    result["invite"] = db.execute("SELECT invite FROM boards WHERE id=?", (board["id"],)).fetchone()[0]
            self.signal.notify_all()
        return self.json(result)

    def sync(self, request, board_id):
        query = parse_qs(request.get("QUERY_STRING", ""))
        after = query.get("after", [None])[0]
        live = query.get("live", [""])[0]
        require(after is None or (after.isascii() and after.isdecimal() and len(after) <= 18))
        after = int(after) if after is not None else None
        deadline = time.monotonic() + 2.5
        with self.signal:
            while True:
                now = time.monotonic()
                self.prune_ephemeral(now)
                version = f"{self.live_version}.{self.live_seq}"
                with self.store.connect() as db:
                    db.execute("BEGIN")
                    board, actor = self.access(db, request, board_id)
                    head = db.execute("SELECT COALESCE(MAX(seq),0) FROM operations WHERE board=?", (board_id,)).fetchone()[0]
                    if after is None or after > head or not live.startswith(self.live_version + "."):
                        result = {"objects": self.store.snapshot(db, board_id), "cursor": head}
                        saved_view = self.store.get_view(db, board_id)
                        if saved_view:
                            result["view"] = saved_view
                    else:
                        rows = db.execute(
                            "SELECT * FROM operations WHERE board=? AND seq>? ORDER BY seq LIMIT 200", (board_id, after),
                        ).fetchall()
                        result = {"events": [self.store.result(row) for row in rows], "cursor": rows[-1]["seq"] if rows else after}
                    if "objects" in result or result["events"] or version != live or now >= deadline:
                        result.update(
                            schema=1, title=board["title"], grid=self.store.get_grid(db, board_id), live=version,
                            previews=[{"id": item["id"], "value": item["value"]}
                                      for (other_board, other_actor), item in self.previews.items()
                                      if other_board == board_id and other_actor != actor],
                            cursors=[{"role": item["role"], "point": item["point"]}
                                     for (other_board, other_actor), item in self.cursors.items()
                                     if other_board == board_id and other_actor != actor],
                            lasers=[{"role": item["role"], "points": item["points"]}
                                    for (other_board, other_actor), item in self.lasers.items()
                                    if other_board == board_id and other_actor != actor],
                        )
                        follow = self.follows.get(board_id)
                        if follow and not actor.startswith("teacher:"):
                            result["follow"] = {k: follow[k] for k in ("id", "left", "top", "right", "bottom")}
                        if actor.startswith("teacher:"):
                            result["invite"] = board["invite"]
                        return self.json(result)
                self.signal.wait(min(deadline - now, 0.8))

    def prune_ephemeral(self, now):
        changed = False
        for bucket in (self.previews, self.cursors, self.lasers):
            expired = [key for key, item in bucket.items() if item["until"] <= now]
            for key in expired:
                del bucket[key]
                changed = True
        expired_follows = [bid for bid, item in self.follows.items() if item["until"] <= now]
        for bid in expired_follows:
            del self.follows[bid]
            changed = True
        if changed:
            self.live_seq += 1

    @staticmethod
    def static(method, path):
        files = {
            "/": ("index.html", "text/html"),
            "/style.css": ("style.css", "text/css"),
            "/app.js": ("app.js", "text/javascript"),
            "/canvas.js": ("canvas.js", "text/javascript"),
            "/storage.js": ("storage.js", "text/javascript"),
            "/sw.js": ("sw.js", "text/javascript"),
        }
        if method == "GET" and (path in files or re.fullmatch(r"/(?:board|join)/[a-f0-9-]{36}", path)):
            name, mime = files.get(path, files["/"])
            return 200, [("Content-Type", mime + "; charset=utf-8"), ("Cache-Control", "no-cache")], (STATIC / name).read_bytes()
        raise ApiError(404, "Страница не найдена.")


def create_app():
    secure = os.environ.get("DESK_SECURE") == "1"
    return App(Store(os.environ.get("DESK_DB", "data/desk.sqlite3"), os.environ.get("DESK_PASSWORD")), secure)
