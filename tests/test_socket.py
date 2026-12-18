import asyncio
import json
import tempfile
import threading
import time
import unittest
from contextlib import contextmanager
from pathlib import Path
from unittest.mock import patch

from websockets.exceptions import ConnectionClosed, InvalidStatus
from websockets.sync.client import connect

import desk.web
from desk.asgi import LiveBoard
from desk.store import encode
from tests.asgi_server import serve
from tests.test_desk import Client, PASSWORD, identity, put, stroke


def send(ws, kind, **fields):
    ws.send(json.dumps(dict(type=kind, **fields)))


def receive(ws, predicate, timeout=3):
    deadline = time.monotonic() + timeout
    while True:
        frame = json.loads(ws.recv(timeout=max(0, deadline - time.monotonic())))
        if predicate(frame):
            return frame


def state(ws, predicate=lambda frame: True):
    return receive(ws, lambda frame: frame["type"] == "state" and predicate(frame))


class SocketTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.base = self.enterContext(serve(Path(temporary.name) / "desk.sqlite3", PASSWORD))
        self.teacher = Client(self.base)
        self.teacher.call("/api/login", {"password": PASSWORD})
        board = self.teacher.call("/api/boards", {"title": "Урок"})["id"]
        self.path = "/api/boards/" + board
        self.invite = self.teacher.call(self.path + "/sync")["invite"]
        self.teacher.call(self.path + "/leave", {
            "role": "teacher", "client": self.teacher.actor, "connection": self.teacher.connection,
        })

    @contextmanager
    def open(self, role="teacher", client=None, path=None, invite=None, **options):
        cookies = "; ".join(f"{cookie.name}={cookie.value}" for cookie in client.cookies) if client else ""
        target = path or self.path
        token = self.invite if invite is None else invite
        with connect(
            self.base.replace("http://", "ws://", 1) + target + "/ws",
            origin=self.base, additional_headers=options.pop("additional_headers", {"Cookie": cookies}), **options,
        ) as ws:
            send(ws, "hello", client=client.actor if client else identity(), role=role,
                 **({"invite": token} if role == "guest" else {}))
            yield ws

    def test_authentication_with_multiple_cookie_headers(self):
        session = "; ".join(f"{cookie.name}={cookie.value}" for cookie in self.teacher.cookies)
        with self.open(client=self.teacher, additional_headers=[("Cookie", session), ("Cookie", "theme=light")]) as ws:
            self.assertEqual(state(ws)["state"]["participants"], 1)

    def test_preview_delta_commit_and_immediate_departure(self):
        path = self.path
        with self.open(client=self.teacher) as teacher:
            self.assertEqual(state(teacher)["state"]["participants"], 1)
            with self.open("guest") as guest:
                self.assertEqual(state(guest)["state"]["participants"], 2)
                state(teacher, lambda frame: frame["state"]["participants"] == 2)
                draw = put(stroke())
                object_id = draw["object"]
                start = {**draw["value"], "points": [[12, 14]]}
                send(teacher, "preview", data={"id": object_id, "item": start})
                self.assertEqual(state(guest)["preview"]["replace"], [{"id": object_id, "value": start}])
                append = {"id": object_id, "offset": 1, "points": [[18, 19]]}
                send(teacher, "preview", data=append)
                patch_frame = state(guest)["preview"]
                self.assertEqual(patch_frame["append"], [append])
                self.assertEqual(patch_frame["replace"], [])
                send(teacher, "preview", data={**append, "offset": 1})
                self.assertEqual(receive(teacher, lambda f: f["type"] == "preview_reset")["id"], object_id)

                send(guest, "presence", data={"cursor": [13, 14], "laser": [[1, 2]]})
                remote = state(teacher, lambda frame: bool(frame["state"]["lasers"]))["state"]
                cursor = remote["cursors"][0]
                self.assertEqual((cursor["role"], cursor["point"]), ("guest", [13, 14]))
                self.assertRegex(cursor["id"], r"^[a-f0-9]{16}$")
                self.assertEqual(remote["lasers"], [{"role": "guest", "points": [[1, 2]]}])
                reply = identity()
                send(teacher, "operation", data=draw, reply=reply)
                ack = receive(teacher, lambda f: f["type"] == "ack")
                self.assertEqual(ack["result"]["status"], "applied")
                event = state(guest, lambda f: bool(f["state"].get("events")))
                self.assertEqual(event["state"]["events"][0]["id"], draw["id"])
                self.assertEqual(event["preview"]["remove"], [object_id])
                send(guest, "ping")
                receive(guest, lambda f: f["type"] == "pong")
                self.teacher.call(path + "/name", {"title": "Новая тема"})
                state(guest, lambda f: f["state"]["title"] == "Новая тема")
            state(teacher, lambda frame: frame["state"]["participants"] == 1)

    def test_batch_over_two_hundred_objects_can_be_undone_together(self):
        items = [put(stroke()) for _ in range(201)]
        with self.open(client=self.teacher) as teacher:
            state(teacher)
            send(teacher, "operation", data={"id": identity(), "kind": "batch", "ops": items}, reply=identity())
            response = receive(teacher, lambda frame: frame["type"] == "ack")["result"]
            self.assertEqual(len(response["changes"]), len(items))
            self.assertEqual(response["status"], "applied")
            send(teacher, "operation", data={"id": identity(), "kind": "undo"}, reply=identity())
            response = receive(teacher, lambda frame: frame["type"] == "ack")["result"]
            self.assertEqual(len(response["changes"]), len(items))
            self.assertTrue(all(change["value"] is None for change in response["changes"]))

    def test_ack_replay_with_original_actor_after_reconnection(self):
        op = put(stroke())
        with self.open(client=self.teacher) as teacher:
            state(teacher)
            send(teacher, "operation", data=op, reply=identity())
            original = receive(teacher, lambda f: f["type"] == "ack")["result"]
        other_tab = Client(self.base)
        other_tab.call("/api/login", {"password": PASSWORD})
        with self.open(client=other_tab) as ws:
            snapshot = state(ws)["state"]
            self.assertEqual(len(snapshot["objects"]), 1)
            send(ws, "operation", data=op, client=self.teacher.actor, reply=identity())
            replayed = receive(ws, lambda f: f["type"] == "ack")["result"]
            self.assertEqual(replayed, original)

    def test_access_origin_and_revocation(self):
        with self.assertRaises(InvalidStatus) as rejected:
            with connect(self.base.replace("http://", "ws://", 1) + self.path + "/ws", origin="https://elsewhere.test"):
                pass
        self.assertEqual(rejected.exception.response.status_code, 403)
        with self.open() as unknown:
            self.assertEqual(receive(unknown, lambda f: f["type"] == "error")["status"], 401)
        with self.open("guest") as guest:
            state(guest)
            self.teacher.call(self.path + "/invite", {})
            self.assertEqual(receive(guest, lambda f: f["type"] == "error")["status"], 403)
            with self.assertRaises(ConnectionClosed):
                guest.recv(timeout=2)

    def test_operations_extend_socket_lifetime_without_ping(self):
        with patch("desk.web.PARTICIPANT_WINDOW", 0.8), self.open(client=self.teacher) as ws:
            state(ws)
            for _ in range(4):
                time.sleep(0.3)
                send(ws, "operation", data=put(stroke()), client=identity(), reply=identity())
                self.assertEqual(receive(ws, lambda f: f["type"] == "ack")["result"]["status"], "applied")

    def test_missing_heartbeat_expires_connection(self):
        with self.open(client=self.teacher) as teacher:
            state(teacher)
            with self.open("guest") as guest:
                with patch("desk.web.PARTICIPANT_WINDOW", 0.3):
                    state(guest)
                    send(guest, "ping")
                    receive(guest, lambda f: f["type"] == "pong")
                state(teacher, lambda frame: frame["state"]["participants"] == 2)
                state(teacher, lambda frame: frame["state"]["participants"] == 1)
                self.assertEqual(receive(guest, lambda f: f["type"] == "error")["status"], 408)

    def test_multiple_previews_persist_through_commit_cancel_and_replay(self):
        with self.open(client=self.teacher) as teacher:
            state(teacher)
            with self.open("guest") as guest:
                state(guest)
                state(teacher, lambda frame: frame["state"]["participants"] == 2)
                first = put({**stroke(), "points": [[10, 10], [20, 10]]})
                second = put({**stroke(), "points": [[10, 30], [20, 30]]})
                third = put({**stroke(), "points": [[10, 50]]})
                seen = {}

                def apply_patch(frame):
                    patch_data = frame["preview"]
                    for oid in patch_data["remove"]:
                        seen.pop(oid, None)
                    for item in patch_data["replace"]:
                        seen[item["id"]] = item["value"]
                    for item in patch_data["append"]:
                        prev = seen[item["id"]]
                        seen[item["id"]] = {**prev, "points": prev["points"] + item["points"]}
                    return patch_data

                send(teacher, "preview", data={"id": first["object"], "item": first["value"]})
                p1 = apply_patch(state(guest, lambda f: any(p["id"] == first["object"] for p in f["preview"]["replace"])))
                self.assertEqual(p1["remove"], [])

                send(teacher, "preview", data={"id": second["object"], "item": second["value"]})
                p2 = apply_patch(state(guest, lambda f: any(p["id"] == second["object"] for p in f["preview"]["replace"])))
                self.assertEqual(p2["remove"], [])

                send(teacher, "preview", data={"id": third["object"], "item": third["value"]})
                p3 = apply_patch(state(guest, lambda f: any(p["id"] == third["object"] for p in f["preview"]["replace"])))
                self.assertEqual(p3["remove"], [])
                self.assertEqual(set(seen), {first["object"], second["object"], third["object"]})

                send(teacher, "preview", data={"id": third["object"], "offset": 1, "points": [[30, 50]]})
                p_append = apply_patch(state(guest, lambda f: bool(f["preview"]["append"])))
                self.assertEqual(p_append["remove"], [])
                self.assertEqual(seen[third["object"]]["points"], [[10, 50], [30, 50]])

                send(teacher, "operation", data=first, reply=identity())
                ack1 = receive(teacher, lambda f: f["type"] == "ack")["result"]
                self.assertEqual(ack1["status"], "applied")
                f1 = state(guest, lambda f: any(e["id"] == first["id"] for e in f["state"].get("events", [])))
                self.assertEqual(apply_patch(f1)["remove"], [first["object"]])
                self.assertEqual(set(seen), {second["object"], third["object"]})

                # Matching cancel removes only second, leaving third visible.
                send(teacher, "preview", data={"id": second["object"], "item": None})
                f_cancel = state(guest, lambda f: second["object"] in f["preview"]["remove"])
                self.assertEqual(apply_patch(f_cancel)["remove"], [second["object"]])
                self.assertEqual(set(seen), {third["object"]})

                third_full = {**third, "value": {**third["value"], "points": [[10, 50], [30, 50]]}}
                send(teacher, "operation", data=third_full, reply=identity())
                ack3 = receive(teacher, lambda f: f["type"] == "ack")["result"]
                self.assertEqual(ack3["status"], "applied")
                f3 = state(guest, lambda f: any(e["id"] == third_full["id"] for e in f["state"].get("events", [])))
                self.assertEqual(apply_patch(f3)["remove"], [third["object"]])
                self.assertEqual(seen, {})

                # Idempotent replay of first preserves original result without duplicate objects.
                send(teacher, "operation", data=first, client=self.teacher.actor, reply=identity())
                replayed = receive(teacher, lambda f: f["type"] == "ack")["result"]
                self.assertEqual(replayed, ack1)
                objects = self.teacher.call(self.path + "/sync")["objects"]
                self.assertEqual([obj["id"] for obj in objects], [first["object"], third["object"]])

    def test_previews_bounded_expire_and_clean_up_on_disconnect(self):
        with self.open("guest") as guest:
            state(guest)
            with patch("desk.web.MAX_PREVIEWS_PER_ACTOR", 2), self.open(client=self.teacher) as teacher:
                state(teacher)
                state(guest, lambda frame: frame["state"]["participants"] == 2)
                ids = [identity(), identity(), identity()]
                for idx, oid in enumerate(ids):
                    send(teacher, "preview", data={"id": oid, "item": {**stroke(), "points": [[10 + idx * 10, 20]]}})
                    frame = state(guest, lambda f, target=oid: any(p["id"] == target for p in f["preview"]["replace"]))
                    if idx == 2:
                        self.assertEqual(frame["preview"]["remove"], [ids[0]])
            # Disconnect removes remaining previews for that connection.
            removed = set()
            while not {ids[1], ids[2]} <= removed:
                frame = state(guest)
                removed.update(frame["preview"]["remove"])
            self.assertTrue({ids[1], ids[2]} <= removed)

        self.assertGreater(desk.web.PREVIEW_WINDOW, 12)
        with patch("desk.web.PREVIEW_WINDOW", 0.25), self.open("guest") as guest:
            state(guest)
            with self.open(client=self.teacher) as teacher:
                state(teacher)
                oid = identity()
                send(teacher, "preview", data={"id": oid, "item": {**stroke(), "points": [[40, 40]]}})
                state(guest, lambda f: any(p["id"] == oid for p in f["preview"]["replace"]))
                state(guest, lambda f: oid in f["preview"]["remove"])

    def test_blocked_ack_send_allows_preview_intake_and_retains_finished_preview(self):
        original_send = LiveBoard.send_json
        ack_blocked = threading.Event()
        gate = {"loop": None, "event": None, "held": False}

        async def block_first_ack(client, message):
            if message["type"] == "ack" and (client.actor or "").startswith("teacher:") and not gate["held"]:
                gate["held"] = True
                gate["loop"] = asyncio.get_running_loop()
                gate["event"] = asyncio.Event()
                async with client.send_lock:
                    ack_blocked.set()
                    await gate["event"].wait()
                    await client.send({"type": "websocket.send", "text": encode(message)})
                return
            await original_send(client, message)

        with patch.object(LiveBoard, "send_json", block_first_ack), self.open(client=self.teacher) as teacher:
            state(teacher)
            with self.open("guest") as guest:
                state(guest)
                state(teacher, lambda frame: frame["state"]["participants"] == 2)
                first = put({**stroke(), "points": [[10, 10], [30, 10]]})
                second = put({**stroke(), "points": [[10, 40], [30, 40]]})
                try:
                    send(teacher, "preview", data={"id": first["object"], "item": first["value"]})
                    state(guest, lambda f: any(p["id"] == first["object"] for p in f["preview"]["replace"]))
                    send(teacher, "operation", data=first, reply=identity())
                    self.assertTrue(ack_blocked.wait(3), "First ack send was not blocked")
                    f1 = state(guest, lambda f: any(e["id"] == first["id"] for e in f["state"].get("events", [])))
                    self.assertEqual(f1["preview"]["remove"], [first["object"]])

                    # Submit second stroke preview while the first ack transmission is blocked.
                    send(teacher, "preview", data={"id": second["object"], "item": {**second["value"], "points": [[10, 40]]}})
                    state(guest, lambda f: any(p["id"] == second["object"] for p in f["preview"]["replace"]))
                    send(teacher, "preview", data={"id": second["object"], "offset": 1, "points": [[30, 40]]})
                    state(guest, lambda f: any(p["id"] == second["object"] for p in f["preview"]["append"]))

                    # Hold past LIVE_WINDOW (3s) so prune_ephemeral runs multiple cycles before second stroke commits.
                    time.sleep(desk.web.LIVE_WINDOW + 0.6)
                    send(teacher, "presence", data={"cursor": [55, 65]})
                    removed_during_hold = set()
                    while True:
                        frame = state(guest)
                        removed_during_hold.update(frame["preview"]["remove"])
                        if any(c["point"] == [55, 65] for c in frame["state"]["cursors"]):
                            break
                    self.assertNotIn(second["object"], removed_during_hold)
                finally:
                    if gate["loop"] and gate["event"]:
                        gate["loop"].call_soon_threadsafe(gate["event"].set)

                ack1 = receive(teacher, lambda f: f["type"] == "ack")["result"]
                self.assertEqual(ack1["status"], "applied")
                send(teacher, "operation", data=second, reply=identity())
                ack2 = receive(teacher, lambda f: f["type"] == "ack")["result"]
                self.assertEqual(ack2["status"], "applied")
                f2 = state(guest, lambda f: any(e["id"] == second["id"] for e in f["state"].get("events", [])))
                self.assertEqual(f2["preview"]["remove"], [second["object"]])

    def test_multi_ack_backlog_keeps_queued_previews_alive(self):
        with patch("desk.web.PREVIEW_WINDOW", 0.5), self.open("guest") as guest:
            state(guest)
            with self.open(client=self.teacher) as teacher:
                state(teacher)
                state(guest, lambda frame: frame["state"]["participants"] == 2)
                first = put({**stroke(), "points": [[10, 10], [30, 10]]})
                second = put({**stroke(), "points": [[10, 30], [30, 30]]})
                third = put({**stroke(), "points": [[10, 50], [30, 50]]})
                for op in (first, second, third):
                    send(teacher, "preview", data={"id": op["object"], "item": op["value"]})
                    state(guest, lambda f, target=op["object"]: any(p["id"] == target for p in f["preview"]["replace"]))

                removed = set()
                def drain_until(predicate):
                    while True:
                        frame = state(guest)
                        removed.update(frame["preview"]["remove"])
                        if predicate(frame):
                            return frame

                time.sleep(0.28)
                send(teacher, "operation", data=first, reply=identity())
                self.assertEqual(receive(teacher, lambda f: f["type"] == "ack")["result"]["status"], "applied")
                drain_until(lambda f: any(e["id"] == first["id"] for e in f["state"].get("events", [])))
                self.assertNotIn(third["object"], removed)

                # Sleep past original 0.5s PREVIEW_WINDOW; operation progress must refresh third preview.
                time.sleep(0.32)
                send(teacher, "operation", data=second, reply=identity())
                self.assertEqual(receive(teacher, lambda f: f["type"] == "ack")["result"]["status"], "applied")
                drain_until(lambda f: any(e["id"] == second["id"] for e in f["state"].get("events", [])))
                self.assertNotIn(third["object"], removed)

                time.sleep(0.32)
                send(teacher, "operation", data=third, reply=identity())
                self.assertEqual(receive(teacher, lambda f: f["type"] == "ack")["result"]["status"], "applied")
                f3 = drain_until(lambda f: any(e["id"] == third["id"] for e in f["state"].get("events", [])))
                self.assertEqual(f3["preview"]["remove"], [third["object"]])

                # Orphaned preview with no subsequent operation progress still expires cleanly.
                orphan = identity()
                send(teacher, "preview", data={"id": orphan, "item": {**stroke(), "points": [[10, 70], [30, 70]]}})
                state(guest, lambda f: any(p["id"] == orphan for p in f["preview"]["replace"]))
                state(guest, lambda f: orphan in f["preview"]["remove"])

    def test_lesson_scope_and_view_only_socket_enforcement(self):
        lesson1 = self.teacher.call(self.path + "/lessons", {"title": "Дроби", "day": "2026-12-11"})["id"]
        lesson2 = self.teacher.call(self.path + "/lessons", {"title": "Уравнения", "day": "2026-12-12"})["id"]
        l1_path = "/api/boards/" + lesson1
        l2_path = "/api/boards/" + lesson2

        board_view = self.teacher.call(self.path + "/invite", {
            "action": "create", "scope": "board", "lesson": None, "mode": "view",
        })["link"]
        lesson_edit = self.teacher.call(self.path + "/invite", {
            "action": "create", "scope": "lesson", "lesson": lesson1, "mode": "edit",
        })["link"]
        lesson_view = self.teacher.call(self.path + "/invite", {
            "action": "create", "scope": "lesson", "lesson": lesson1, "mode": "view",
        })["link"]
        future_lesson = self.teacher.call(self.path + "/lessons", {"title": "Будущее занятие", "day": "2026-12-13"})["id"]
        future_path = "/api/boards/" + future_lesson
        other_board = self.teacher.call("/api/boards", {"title": "Другая доска"})["id"]
        other_path = "/api/boards/" + other_board

        # A valid lesson link outside its scope returns 403 scope_denied and closes the socket.
        for token in (lesson_edit["token"], lesson_view["token"]):
            for forbidden in (self.path, l2_path, future_path, other_path, "/api/boards/" + identity()):
                with self.open("guest", path=forbidden, invite=token) as ws:
                    err = receive(ws, lambda f: f["type"] == "error")
                    self.assertEqual((err["status"], err.get("code")), (403, "scope_denied"))
                    with self.assertRaises(ConnectionClosed):
                        ws.recv(timeout=2)

        # View-only socket receives live updates, previews, cursors, lasers, and follow; can send cursor/laser.
        with self.open(client=self.teacher, path=l1_path) as teacher, \
                self.open("guest", path=l1_path, invite=lesson_view["token"]) as viewer:
            initial = state(viewer)["state"]
            self.assertEqual((initial["scope"], initial["mode"]), ("lesson", "view"))
            state(teacher, lambda f: f["state"]["participants"] == 2)

            draw = put(stroke("#275fe5"))
            send(teacher, "preview", data={"id": draw["object"], "item": draw["value"]})
            state(viewer, lambda f: any(p["id"] == draw["object"] for p in f["preview"]["replace"]))
            send(teacher, "operation", data=draw, reply=identity())
            self.assertEqual(receive(teacher, lambda f: f["type"] == "ack")["result"]["status"], "applied")
            state(viewer, lambda f: any(e["id"] == draw["id"] for e in f["state"].get("events", [])))

            follow_id = identity()
            box = {"left": 0, "top": 0, "right": 500, "bottom": 400}
            send(teacher, "presence", data={"cursor": [10, 20], "laser": [[10, 20], [30, 40]], "follow": {"id": follow_id, **box}})
            seen = state(viewer, lambda f: f["state"].get("follow", {}).get("id") == follow_id)["state"]
            self.assertEqual(seen["cursors"][0]["point"], [10, 20])
            self.assertEqual(seen["lasers"][0]["points"], [[10, 20], [30, 40]])

            send(viewer, "presence", data={"cursor": [50, 60], "laser": [[50, 60]]})
            seen_by_teacher = state(teacher, lambda f: bool(f["state"]["lasers"]))["state"]
            self.assertEqual(seen_by_teacher["cursors"][0]["point"], [50, 60])
            self.assertEqual(seen_by_teacher["lasers"][0]["points"], [[50, 60]])

        # View-only sockets reject operation, preview, and persisted presence (save_view / follow) with 403 + close.
        for token, target in ((board_view["token"], self.path), (lesson_view["token"], l1_path)):
            for kind, data, extra in (
                ("operation", put(stroke()), {"reply": identity()}),
                ("preview", {"id": identity(), "item": stroke()}, {}),
                ("presence", {"save_view": {"left": 1, "top": 2, "right": 100, "bottom": 100}}, {}),
                ("presence", {"follow": {"id": identity(), "left": 1, "top": 2, "right": 100, "bottom": 100}}, {}),
            ):
                with self.open("guest", path=target, invite=token) as ws:
                    self.assertEqual(state(ws)["state"]["mode"], "view")
                    send(ws, kind, data=data, **extra)
                    self.assertEqual(receive(ws, lambda f: f["type"] == "error")["status"], 403)
                    with self.assertRaises(ConnectionClosed):
                        ws.recv(timeout=2)

    def test_individual_assignment_and_archive_revocation_evict_matching_sockets(self):
        lesson1 = self.teacher.call(self.path + "/lessons", {"title": "Дроби", "day": "2026-12-11"})["id"]
        l1_path = "/api/boards/" + lesson1
        student_id = self.teacher.call("/api/students", {"name": "Алиса", "username": "alice_ws"})["id"]
        self.teacher.call(self.path + "/assignment", {"student": student_id})

        board_view = self.teacher.call(self.path + "/invite", {
            "action": "create", "scope": "board", "lesson": None, "mode": "view",
        })["link"]
        lesson_edit = self.teacher.call(self.path + "/invite", {
            "action": "create", "scope": "lesson", "lesson": lesson1, "mode": "edit",
        })["link"]

        with self.open("guest", path=self.path, invite=self.invite) as default_ws, \
                self.open("guest", path=self.path, invite=board_view["token"]) as bv_ws, \
                self.open("guest", path=l1_path, invite=lesson_edit["token"]) as le_ws:
            self.assertEqual(state(default_ws)["state"]["scope"], "board")
            self.assertEqual(state(bv_ws)["state"]["mode"], "view")
            self.assertEqual(state(le_ws)["state"]["scope"], "lesson")

            # Revoking lesson_edit evicts ONLY le_ws with link_revoked; default_ws and bv_ws keep working.
            self.teacher.call(self.path + "/invite", {"action": "revoke", "id": lesson_edit["id"]})
            err = receive(le_ws, lambda f: f["type"] == "error")
            self.assertEqual((err["status"], err.get("code")), (403, "link_revoked"))
            with self.assertRaises(ConnectionClosed):
                le_ws.recv(timeout=2)
            draw = put(stroke("#14795c"))
            self.teacher.call(self.path + "/operation", draw)
            state(default_ws, lambda f: any(e["id"] == draw["id"] for e in f["state"].get("events", [])))
            state(bv_ws, lambda f: any(e["id"] == draw["id"] for e in f["state"].get("events", [])))

            # Reassigning / unassigning with revokeGuestLinks=True evicts ALL remaining guest sockets.
            self.teacher.call(self.path + "/assignment", {"student": None, "revokeGuestLinks": True})
            for ws in (default_ws, bv_ws):
                err = receive(ws, lambda f: f["type"] == "error")
                self.assertEqual((err["status"], err.get("code")), (403, "link_revoked"))
                with self.assertRaises(ConnectionClosed):
                    ws.recv(timeout=2)

        # Archiving student evicts open guest sockets on both root and lesson.
        self.teacher.call(self.path + "/assignment", {"student": student_id})
        fresh_default = self.teacher.call(self.path + "/sync")["invite"]
        fresh_lesson = self.teacher.call(self.path + "/invite", {
            "action": "create", "scope": "lesson", "lesson": lesson1, "mode": "view",
        })["link"]
        with self.open("guest", path=self.path, invite=fresh_default) as root_ws, \
                self.open("guest", path=l1_path, invite=fresh_lesson["token"]) as lesson_ws:
            state(root_ws)
            state(lesson_ws)
            self.teacher.call(f"/api/students/{student_id}/archive", {})
            for ws in (root_ws, lesson_ws):
                err = receive(ws, lambda f: f["type"] == "error")
                self.assertEqual((err["status"], err.get("code")), (403, "link_revoked"))
                with self.assertRaises(ConnectionClosed):
                    ws.recv(timeout=2)
