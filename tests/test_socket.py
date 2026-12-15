import json
import tempfile
import time
import unittest
from contextlib import contextmanager
from pathlib import Path
from unittest.mock import patch

from websockets.exceptions import ConnectionClosed, InvalidStatus
from websockets.sync.client import connect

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
    def open(self, role="teacher", client=None, **options):
        cookies = "; ".join(f"{cookie.name}={cookie.value}" for cookie in client.cookies) if client else ""
        with connect(
            self.base.replace("http://", "ws://", 1) + self.path + "/ws",
            origin=self.base, additional_headers=options.pop("additional_headers", {"Cookie": cookies}), **options,
        ) as ws:
            send(ws, "hello", client=client.actor if client else identity(), role=role,
                 **({"invite": self.invite} if role == "guest" else {}))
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
