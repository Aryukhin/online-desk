import asyncio
import json
import re
import uuid
from collections import defaultdict
from contextlib import suppress

from a2wsgi import WSGIMiddleware

from .protocol import TOKEN, ApiError, is_uuid, require
from .store import encode
from .web import create_app


BOARD_SOCKET = re.compile(r"/api/boards/([^/]+)/ws")
MAX_FRAME = 1_600_000
OUTBOX_LIMIT = 128


class Disconnected(Exception):
    pass


class LiveBoard:
    def __init__(self, web, board, cookie, receive, send, changed):
        self.web = web
        self.board = board
        self.cookie = cookie
        self.receive = receive
        self.send = send
        self.changed = changed
        self.connection = str(uuid.uuid4())
        self.actor = None
        self.cursor = None
        self.generation = None
        self.resume = None
        self.previews = {}
        self.last_live = None
        self.send_lock = asyncio.Lock()
        self.outbox = asyncio.Queue(maxsize=OUTBOX_LIMIT)

    async def read(self):
        message = await self.receive()
        if message["type"] == "websocket.disconnect":
            raise Disconnected()
        text = message.get("text")
        if text is None:
            raise ApiError(400, "Ожидается текстовое сообщение JSON.")
        if len(text.encode()) > MAX_FRAME:
            raise ApiError(413, "Слишком большое сообщение.")
        try:
            data = json.loads(text)
        except (ValueError, RecursionError):
            raise ApiError(400, "Некорректный JSON.") from None
        require(isinstance(data, dict))
        return data

    async def send_json(self, message):
        async with self.send_lock:
            await self.send({"type": "websocket.send", "text": encode(message)})

    async def join(self):
        hello = await asyncio.wait_for(self.read(), 5)
        client, role = hello.get("client"), hello.get("role")
        require(hello.get("type") == "hello" and is_uuid(client) and role in ("teacher", "student", "guest"))
        self.credentials = {"HTTP_COOKIE": self.cookie, "HTTP_X_DESK_CLIENT": client, "HTTP_X_DESK_ROLE": role}
        if role == "guest":
            token = hello.get("invite")
            require(isinstance(token, str) and TOKEN.fullmatch(token))
            self.credentials["HTTP_AUTHORIZATION"] = "Bearer " + token
        self.actor = await asyncio.to_thread(self.web.socket_join, self.credentials, self.board, self.connection)
        if "cursor" in hello or "resume" in hello:
            self.resume = (hello.get("cursor"), hello.get("resume"))

    def preview_patch(self, previews):
        following = {}
        replacements, appends = [], []
        for preview in previews:
            key, value, revision = preview["id"], preview["value"], preview["revision"]
            points = value.get("points", [])
            count = len(points)
            previous = self.previews.get(key)
            following[key] = (revision, count)
            if previous == following[key]:
                continue
            if count and previous and previous[0] == revision and previous[1] < count:
                offset = previous[1]
                appends.append({"id": key, "offset": offset, "points": points[offset:]})
            else:
                replacements.append({"id": key, "value": value})
        removed = list(self.previews.keys() - following.keys())
        self.previews = following
        return {"replace": replacements, "append": appends, "remove": removed}

    async def publish(self):
        while True:
            await self.changed.wait()
            self.changed.clear()
            resume, self.resume = self.resume, None
            state, more, generation = await asyncio.to_thread(
                self.web.socket_state, self.credentials, self.board, self.connection, self.cursor, resume, self.generation,
            )
            state.pop("live")
            patch = self.preview_patch(state.pop("previews"))
            live = {key: value for key, value in state.items() if key not in ("events", "objects", "view")}
            if "objects" in state or live != self.last_live or state.get("events") or any(patch.values()):
                await self.send_json({"type": "state", "state": state, "preview": patch})
                self.last_live = live
            self.cursor = state["cursor"]
            self.generation = generation
            if more:
                self.changed.set()

    async def write_loop(self):
        while True:
            message = await self.outbox.get()
            await self.send_json(message)

    async def read_loop(self):
        while True:
            message = await self.read()
            kind = message.get("type")
            if kind == "ping":
                await asyncio.to_thread(self.web.socket_ping, self.credentials, self.board, self.connection)
                await self.outbox.put({"type": "pong"})
                continue
            require(kind in ("operation", "preview", "presence"))
            payload, reply = message.get("data"), message.get("reply")
            require(isinstance(payload, dict) and (reply is None or is_uuid(reply)))
            credentials = self.credentials
            if kind == "operation":
                # Queued actions can originate in an earlier tab for the same account.
                client = message.get("client", self.credentials["HTTP_X_DESK_CLIENT"])
                require(is_uuid(client) and reply is not None)
                credentials = {**credentials, "HTTP_X_DESK_CLIENT": client}
            try:
                result = await asyncio.to_thread(
                    self.web.apply_change, credentials, self.board, kind, payload, self.connection, self.actor,
                )
            except ApiError as error:
                if error.status in (401, 403, 404, 408) or reply is None:
                    raise
                ack = {"type": "ack", "reply": reply, "status": error.status, "message": str(error)}
                if error.code:
                    ack["code"] = error.code
                await self.outbox.put(ack)
            else:
                if reply is not None:
                    await self.outbox.put({"type": "ack", "reply": reply, "result": result})
                if "preview_reset" in result:
                    await self.outbox.put({"type": "preview_reset", "id": result["preview_reset"]})

    async def run(self):
        await self.join()
        self.changed.set()
        tasks = [
            asyncio.create_task(self.read_loop()),
            asyncio.create_task(self.write_loop()),
            asyncio.create_task(self.publish()),
        ]
        try:
            done, _ = await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
            for task in done:
                if not task.cancelled() and task.exception() is not None:
                    raise task.exception()
        finally:
            for task in tasks:
                task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)


class DeskASGI:
    def __init__(self, web):
        self.web = web
        self.http = WSGIMiddleware(web, workers=32)
        self.listeners = defaultdict(set)
        self.loop = None
        self.web.on_board_change = self.broadcast

    def broadcast(self, board):
        loop = self.loop
        if loop:
            with suppress(RuntimeError):
                loop.call_soon_threadsafe(self.mark_changed, board)

    def mark_changed(self, board):
        for changed in self.listeners.get(board, ()):
            changed.set()

    async def prune(self):
        while True:
            await asyncio.sleep(0.5)
            if self.listeners:
                await asyncio.to_thread(self.web.expire)

    async def __call__(self, scope, receive, send):
        if scope["type"] == "http":
            await self.http(scope, receive, send)
        elif scope["type"] == "websocket":
            await self.websocket(scope, receive, send)
        elif scope["type"] == "lifespan":
            await self.lifespan(receive, send)

    async def lifespan(self, receive, send):
        if (await receive())["type"] != "lifespan.startup":
            return
        self.loop = asyncio.get_running_loop()
        prune = asyncio.create_task(self.prune())
        await send({"type": "lifespan.startup.complete"})
        try:
            await receive()
        finally:
            prune.cancel()
            with suppress(asyncio.CancelledError):
                await prune
            self.loop = None
        await send({"type": "lifespan.shutdown.complete"})

    async def websocket(self, scope, receive, send):
        match = BOARD_SOCKET.fullmatch(scope["path"])
        headers = dict(scope["headers"])
        host = headers.get(b"host", b"")
        scheme = b"https" if self.web.secure or scope["scheme"] == "wss" else b"http"
        if (not match or not is_uuid(match[1]) or not host
                or headers.get(b"origin") != scheme + b"://" + host):
            await send({"type": "websocket.close", "code": 1008})
            return
        if (await receive())["type"] != "websocket.connect":
            return
        await send({"type": "websocket.accept"})
        board = match[1]
        changed = asyncio.Event()
        cookies = b"; ".join(value for name, value in scope["headers"] if name == b"cookie")
        client = LiveBoard(self.web, board, cookies.decode("latin-1"), receive, send, changed)
        self.listeners[board].add(changed)
        try:
            await client.run()
        except (Disconnected, OSError):
            pass
        except TimeoutError:
            with suppress(OSError):
                await send({"type": "websocket.close", "code": 1008})
        except ApiError as error:
            with suppress(OSError):
                frame = {"type": "error", "status": error.status, "message": str(error)}
                if error.code:
                    frame["code"] = error.code
                await client.send_json(frame)
                await send({"type": "websocket.close", "code": 1008})
        finally:
            self.listeners[board].remove(changed)
            if not self.listeners[board]:
                del self.listeners[board]
            if client.actor:
                await asyncio.to_thread(self.web.socket_leave, board, client.actor, client.connection)


def create_asgi():
    return DeskASGI(create_app())
