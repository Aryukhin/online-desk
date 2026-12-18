import base64
import http.cookiejar
import json
import sqlite3
import tempfile
import threading
import time
import unittest
import uuid
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing, contextmanager
from pathlib import Path
from unittest.mock import patch
from socketserver import ThreadingMixIn
from urllib.error import HTTPError
from urllib.request import HTTPCookieProcessor, Request, build_opener
from wsgiref.simple_server import WSGIRequestHandler, WSGIServer, make_server

from desk.__main__ import backup
from desk.store import Store
from desk.web import App

PASSWORD = "fixture-password-for-desk"


class TestServer(ThreadingMixIn, WSGIServer):
    daemon_threads = False


class QuietHandler(WSGIRequestHandler):
    def log_message(self, *_):
        pass


@contextmanager
def serve(path, password=None, send_sms=None, messengers=None):
    with make_server("127.0.0.1", 0, App(Store(path, password), send_sms=send_sms, messengers=messengers), TestServer, QuietHandler) as server:
        thread = threading.Thread(target=server.serve_forever)
        thread.start()
        try:
            yield f"http://127.0.0.1:{server.server_port}"
        finally:
            server.shutdown()
            thread.join()


def identity():
    return str(uuid.uuid4())


class Client:
    def __init__(self, base, token=None, role=None):
        self.base = base
        self.token = token
        self.role = role
        self.actor = identity()
        self.connection = identity()
        self.cookies = http.cookiejar.CookieJar()
        self.http = build_opener(HTTPCookieProcessor(self.cookies))

    def call(self, path, payload=None):
        headers = {"X-Desk-Client": self.actor, "X-Desk-Connection": self.connection}
        if self.role:
            headers["X-Desk-Role"] = self.role
        if self.token:
            headers["Authorization"] = "Bearer " + self.token
        data = None
        if payload is not None:
            data = json.dumps(payload).encode()
            headers["Content-Type"] = "application/json"
        request = Request(self.base + path, data=data, headers=headers)
        with self.http.open(request, timeout=5) as response:
            return json.load(response)


def put(value, object_id=None, expected=None):
    return {"id": identity(), "kind": "put", "object": object_id or identity(), "expected": expected, "value": value}


def stroke(color="#275fe5"):
    return {"type": "stroke", "points": [[12, 14], [18, 19]], "color": color, "width": 4}


class DeskTests(unittest.TestCase):
    def test_teacher_password_minimum(self):
        with tempfile.TemporaryDirectory() as directory:
            store = Store(Path(directory) / "desk.sqlite3", PASSWORD)
            with store.connect() as db:
                with self.assertRaises(ValueError):
                    store.set_password(db, "abcdefg")
                store.set_password(db, "abcdefgh")
                self.assertTrue(store.login(db, "abcdefgh"))

    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.directory = Path(temporary.name)
        self.database = self.directory / "live" / "desk.sqlite3"
        self.base = self.enterContext(serve(self.database, PASSWORD))
        self.teacher = Client(self.base)
        self.teacher.call("/api/login", {"password": PASSWORD})
        self.board = self.teacher.call("/api/boards", {"title": "Урок"})["id"]
        self.path = "/api/boards/" + self.board
        self.token = self.teacher.call(self.path + "/sync")["invite"]
        self.guest = Client(self.base, self.token)

    def sync(self, client=None):
        return (client or self.teacher).call(self.path + "/sync")

    def op(self, op, client=None):
        return (client or self.teacher).call(self.path + "/operation", op)

    def undo(self, client=None):
        return self.op({"id": identity(), "kind": "undo"}, client)

    def redo(self, client=None):
        return self.op({"id": identity(), "kind": "redo"}, client)

    def assert_http(self, status, action, code=None):
        with self.assertRaises(HTTPError) as error:
            action()
        self.assertEqual(error.exception.code, status)
        body = error.exception.read()
        error.exception.close()
        if code is not None:
            self.assertEqual(json.loads(body).get("code"), code)

    def test_round_trip_restart_and_restore(self):
        values = [stroke(), {"type": "text", "text": "Решить x² = 4", "x": -2, "y": 123.5, "color": "#c53947"}]
        for value in values:
            self.op(put(value))
        path = self.directory / "recreated" / "desk.sqlite3"
        started = time.monotonic()
        backup(self.database, path)
        with serve(path) as restored:
            teacher = Client(restored)
            teacher.call("/api/login", {"password": PASSWORD})
            state = teacher.call(self.path + "/sync")
            self.assertEqual(state["schema"], 1)
            self.assertEqual(state["title"], "Урок")
            self.assertEqual(state["invite"], self.token)
            self.assertEqual([item["value"] for item in state["objects"]], values)
            elapsed = time.monotonic() - started
        print(f"SQLite backup + restore + access verification: {elapsed:.2f} s (local fixture)")

    def test_idempotence_and_independent_changes(self):
        before = self.sync()
        teacher = put(stroke())
        guest = put(stroke("#14795c"))
        first = self.op(teacher)
        self.op(guest, self.guest)
        self.assertEqual(self.op(teacher), first)
        delta = self.teacher.call(self.path + "/sync?after=" + str(before["cursor"]) + "&live=" + before["live"])
        self.assertEqual([event["id"] for event in delta["events"]], [teacher["id"], guest["id"]])
        self.assertEqual([item["id"] for item in self.sync()["objects"]], [teacher["object"], guest["object"]])

    def test_invite_isolation_and_revocation(self):
        second = self.teacher.call("/api/boards", {"title": "Другая доска"})["id"]
        self.assert_http(401, lambda: self.guest.call("/api/boards"))
        self.assert_http(403, lambda: self.guest.call("/api/boards/" + second + "/sync"))
        self.assert_http(403, lambda: self.guest.call(self.path + "/name", {"title": "Переименовать"}))
        self.teacher.call(self.path + "/name", {"title": "Алгебра"})
        self.assertEqual(self.sync(self.guest)["title"], "Алгебра")
        new = self.teacher.call(self.path + "/invite", {})["invite"]
        self.assert_http(403, lambda: self.sync(self.guest))
        self.assert_http(403, lambda: self.op(put(stroke()), self.guest))
        self.assertEqual(self.sync(Client(self.base, new))["objects"], [])

    def test_participants_track_tabs_and_notify_waiting_clients(self):
        initial = self.sync()
        self.assertEqual(initial["participants"], 1)
        delta = self.path + "/sync?after=" + str(initial["cursor"]) + "&live=" + initial["live"]
        with ThreadPoolExecutor(max_workers=1) as pool:
            waiting = pool.submit(self.teacher.call, delta)
            self.assertEqual(self.sync(self.guest)["participants"], 2)
            joined = waiting.result(timeout=2)
        self.assertEqual(joined["participants"], 2)

        duplicate = Client(self.base, self.token)
        duplicate.actor = self.guest.actor
        self.assertEqual(self.sync(duplicate)["participants"], 3)
        self.assertEqual(self.sync(self.guest)["participants"], 3)

        other_board = self.teacher.call("/api/boards", {"title": "Другая доска"})["id"]
        self.assertEqual(self.teacher.call("/api/boards/" + other_board + "/sync")["participants"], 1)

        leave = {"client": self.guest.actor, "connection": self.guest.connection, "role": "guest", "invite": self.token}
        self.guest.call(self.path + "/leave", leave)
        self.guest.call(self.path + "/leave", leave)
        self.assertEqual(self.sync(self.guest)["participants"], 2)
        self.assertEqual(self.sync()["participants"], 2)
        self.teacher.call(self.path + "/invite", {})
        self.assertEqual(self.sync()["participants"], 1)

    def test_participants_expire_without_a_heartbeat(self):
        with patch("desk.web.PARTICIPANT_WINDOW", 0.3):
            self.assertEqual(self.sync(self.guest)["participants"], 2)
        initial = self.sync()
        delta = self.path + "/sync?after=" + str(initial["cursor"]) + "&live=" + initial["live"]
        self.assertEqual(self.teacher.call(delta)["participants"], 1)
        self.assertEqual(self.sync(self.guest)["participants"], 2)

    def test_preview_is_transient(self):
        write = put(stroke())
        self.teacher.call(self.path + "/preview", {"id": write["object"], "stroke": write["value"]})
        state = self.sync(self.guest)
        self.assertEqual(state["objects"], [])
        self.assertEqual(state["previews"], [{"id": write["object"], "value": write["value"]}])
        self.op(write)
        state = self.sync(self.guest)
        self.assertEqual(len(state["objects"]), 1)
        self.assertEqual(state["previews"], [])

    def test_undo_only_own_action_and_requires_current_revision(self):
        first = put(stroke())
        self.op(first)
        other = put(stroke("#14795c"))
        self.op(other, self.guest)
        self.assertEqual(self.undo()["status"], "applied")
        self.assertEqual([item["id"] for item in self.sync()["objects"]], [other["object"]])

        create = put(stroke())
        self.op(create)
        move = put({**stroke(), "points": [[30, 40]]}, create["object"], create["id"])
        self.op(move, self.guest)
        self.assertEqual(self.undo()["status"], "conflict")
        self.assertEqual(self.op(put(stroke(), create["object"], create["id"]))["status"], "conflict")
        self.assertEqual(self.undo(self.guest)["status"], "applied")
        self.assertEqual(self.undo()["status"], "applied")
        self.assertEqual(self.undo()["status"], "empty")

    def test_multiple_undos_and_deleted_object_restore(self):
        create = put(stroke())
        self.op(create)
        move = put(stroke("#14795c"), create["object"], create["id"])
        self.op(move)
        self.op({"id": identity(), "kind": "delete", "object": create["object"], "expected": move["id"]})
        self.assertEqual(self.sync()["objects"], [])
        self.assertEqual(self.undo()["change"]["value"], move["value"])
        self.assertEqual(self.undo()["change"]["value"], create["value"])
        self.assertIsNone(self.undo()["change"]["value"])

    def test_undo_skips_conflicted_object_and_redo_restores(self):
        first = put(stroke("#17253d"))
        second = put(stroke("#275fe5"))
        self.op(first)
        self.op(second)
        guest_edit = put({**stroke("#275fe5"), "points": [[99, 99]]}, second["object"], second["id"])
        self.op(guest_edit, self.guest)

        res = self.undo()
        self.assertEqual(res["status"], "applied")
        self.assertTrue(res.get("skipped"))
        self.assertEqual(res["change"]["id"], first["object"])
        self.assertIsNone(res["change"]["value"])
        self.assertEqual([item["id"] for item in self.sync()["objects"]], [second["object"]])

        redone = self.redo()
        self.assertEqual(redone["status"], "applied")
        self.assertEqual(redone["change"]["id"], first["object"])
        self.assertEqual(redone["change"]["value"], first["value"])
        self.assertEqual(len(self.sync()["objects"]), 2)

        self.assertEqual(self.undo()["status"], "applied")
        self.op(put(stroke("#14795c")))
        self.assertEqual(self.redo()["status"], "empty")

    def test_batch_move_delete_undo_and_redo(self):
        a = put(stroke("#17253d"))
        b = put(stroke("#c53947"))
        self.op(a)
        self.op(b)
        move_batch = {
            "id": identity(),
            "kind": "batch",
            "ops": [
                {"kind": "put", "object": a["object"], "expected": a["id"], "value": {**a["value"], "points": [[50, 50], [60, 60]]}},
                {"kind": "put", "object": b["object"], "expected": b["id"], "value": {**b["value"], "points": [[70, 70], [80, 80]]}},
            ],
        }
        moved = self.op(move_batch)
        self.assertEqual(moved["status"], "applied")
        self.assertEqual(len(moved["changes"]), 2)

        del_batch = {
            "id": identity(),
            "kind": "batch",
            "ops": [
                {"kind": "delete", "object": a["object"], "expected": move_batch["id"]},
                {"kind": "delete", "object": b["object"], "expected": move_batch["id"]},
            ],
        }
        self.assertEqual(self.op(del_batch)["status"], "applied")
        self.assertEqual(self.sync()["objects"], [])

        undone = self.undo()
        self.assertEqual(undone["status"], "applied")
        self.assertEqual(len(undone["changes"]), 2)
        self.assertEqual(len(self.sync()["objects"]), 2)

        redone = self.redo()
        self.assertEqual(redone["status"], "applied")
        self.assertEqual(self.sync()["objects"], [])

    def test_multiple_redos_restore_edits_and_delete_with_strict_writes(self):
        create = put(stroke("#17253d"))
        self.assertEqual(self.op(create)["status"], "applied")
        move = put({**stroke("#14795c"), "points": [[40, 50], [60, 70]]}, create["object"], create["id"])
        self.assertEqual(self.op(move)["status"], "applied")
        delete_op = {"id": identity(), "kind": "delete", "object": create["object"], "expected": move["id"]}
        self.assertEqual(self.op(delete_op)["status"], "applied")
        self.assertEqual(self.sync()["objects"], [])

        u1 = self.undo()
        u2 = self.undo()
        u3 = self.undo()
        self.assertEqual(u1["change"]["value"], move["value"])
        self.assertEqual(u2["change"]["value"], create["value"])
        self.assertIsNone(u3["change"]["value"])
        self.assertEqual(self.sync()["objects"], [])

        r1_op = {"id": identity(), "kind": "redo"}
        r1 = self.op(r1_op)
        self.assertEqual(r1["status"], "applied")
        self.assertEqual(r1["change"]["revision"], r1_op["id"])
        self.assertEqual(r1["change"]["source"], create["id"])
        self.assertEqual(r1["change"]["value"], create["value"])
        self.assertEqual(self.op(r1_op), r1)

        # Ordinary writes still require the fresh revision from r1.
        self.assertEqual(self.op(put(stroke("#c53947"), create["object"], create["id"]))["status"], "conflict")
        self.assertEqual(self.op(put(stroke("#c53947"), create["object"], u2["id"]))["status"], "conflict")

        r2_op = {"id": identity(), "kind": "redo"}
        r2 = self.op(r2_op)
        self.assertEqual(r2["status"], "applied")
        self.assertEqual(r2["change"]["revision"], r2_op["id"])
        self.assertEqual(r2["change"]["source"], move["id"])
        self.assertEqual(r2["change"]["value"], move["value"])
        self.assertEqual(self.op(r2_op), r2)

        r3_op = {"id": identity(), "kind": "redo"}
        r3 = self.op(r3_op)
        self.assertEqual(r3["status"], "applied")
        self.assertEqual(r3["change"]["revision"], r3_op["id"])
        self.assertEqual(r3["change"]["source"], delete_op["id"])
        self.assertIsNone(r3["change"]["value"])
        self.assertEqual(self.sync()["objects"], [])
        self.assertEqual(self.redo()["status"], "empty")

        # Undoing again and writing a new edit invalidates the redo stack.
        u4 = self.undo()
        self.assertEqual(u4["status"], "applied")
        self.assertEqual(u4["change"]["value"], move["value"])
        edit_after = put({**stroke("#275fe5"), "points": [[80, 90], [95, 100]]}, create["object"], u4["id"])
        self.assertEqual(self.op(edit_after)["status"], "applied")
        self.assertEqual(self.redo()["status"], "empty")
        objects = self.sync()["objects"]
        self.assertEqual(len(objects), 1)
        self.assertEqual(objects[0]["revision"], edit_after["id"])
        self.assertEqual(objects[0]["source"], edit_after["id"])
        self.assertEqual(objects[0]["value"], edit_after["value"])

    def test_overlapping_batch_redo_and_no_partial_restore_after_collaborator_edit(self):
        a = put(stroke("#17253d"))
        b = put(stroke("#c53947"))
        self.assertEqual(self.op(a)["status"], "applied")
        self.assertEqual(self.op(b)["status"], "applied")
        moved_a = {**a["value"], "points": [[50, 50], [60, 60]]}
        moved_b = {**b["value"], "points": [[70, 70], [80, 80]]}
        batch_move = {
            "id": identity(),
            "kind": "batch",
            "ops": [
                {"kind": "put", "object": a["object"], "expected": a["id"], "value": moved_a},
                {"kind": "put", "object": b["object"], "expected": b["id"], "value": moved_b},
            ],
        }
        self.assertEqual(self.op(batch_move)["status"], "applied")
        batch_del = {
            "id": identity(),
            "kind": "batch",
            "ops": [
                {"kind": "delete", "object": a["object"], "expected": batch_move["id"]},
                {"kind": "delete", "object": b["object"], "expected": batch_move["id"]},
            ],
        }
        self.assertEqual(self.op(batch_del)["status"], "applied")

        u1 = self.undo()
        u2 = self.undo()
        u3 = self.undo()
        self.assertEqual(u1["status"], "applied")
        self.assertEqual(u2["status"], "applied")
        self.assertEqual(u3["status"], "applied")
        self.assertEqual([item["id"] for item in self.sync()["objects"]], [a["object"]])

        r1_op = {"id": identity(), "kind": "redo"}
        r1 = self.op(r1_op)
        self.assertEqual(r1["status"], "applied")
        self.assertEqual(r1["change"]["id"], b["object"])
        self.assertEqual(r1["change"]["revision"], r1_op["id"])
        self.assertEqual(r1["change"]["source"], b["id"])

        # Redo batch_move when `a` still has u2's revision and `b` has r1's redo revision.
        r2_op = {"id": identity(), "kind": "redo"}
        r2 = self.op(r2_op)
        self.assertEqual(r2["status"], "applied")
        self.assertEqual(len(r2["changes"]), 2)
        self.assertTrue(all(change["revision"] == r2_op["id"] for change in r2["changes"]))
        self.assertTrue(all(change["source"] == batch_move["id"] for change in r2["changes"]))
        self.assertEqual({change["id"]: change["value"] for change in r2["changes"]},
                         {a["object"]: moved_a, b["object"]: moved_b})
        self.assertEqual(self.op(r2_op), r2)

        r3_op = {"id": identity(), "kind": "redo"}
        r3 = self.op(r3_op)
        self.assertEqual(r3["status"], "applied")
        self.assertTrue(all(change["revision"] == r3_op["id"] for change in r3["changes"]))
        self.assertTrue(all(change["source"] == batch_del["id"] for change in r3["changes"]))
        self.assertTrue(all(change["value"] is None for change in r3["changes"]))
        self.assertEqual(self.sync()["objects"], [])

        # Collaborator edits one batch member after undo: redo must conflict with no partial restore.
        self.assertEqual(self.undo()["status"], "applied")
        u5 = self.undo()
        self.assertEqual(u5["status"], "applied")
        guest_val = {**b["value"], "points": [[90, 90], [100, 100]]}
        guest_edit = put(guest_val, b["object"], u5["id"])
        self.assertEqual(self.op(guest_edit, self.guest)["status"], "applied")

        self.assertEqual(self.redo()["status"], "conflict")
        by_id = {item["id"]: item for item in self.sync()["objects"]}
        self.assertEqual(by_id[a["object"]]["value"], a["value"])
        self.assertEqual(by_id[a["object"]]["revision"], u5["id"])
        self.assertEqual(by_id[b["object"]]["value"], guest_val)
        self.assertEqual(by_id[b["object"]]["revision"], guest_edit["id"])

        # Even if the collaborator undoes their edit, another actor's undo is not a valid redo predecessor.
        guest_undo = self.undo(self.guest)
        self.assertEqual(guest_undo["status"], "applied")
        self.assertEqual(self.redo()["status"], "conflict")
        by_id = {item["id"]: item for item in self.sync()["objects"]}
        self.assertEqual(by_id[a["object"]]["value"], a["value"])
        self.assertEqual(by_id[a["object"]]["revision"], u5["id"])
        self.assertEqual(by_id[b["object"]]["value"], b["value"])
        self.assertEqual(by_id[b["object"]]["revision"], guest_undo["id"])

    def test_image_upload_accepts_mime_parameters(self):
        request = Request(self.base + self.path + "/assets", data=b"\x89PNG\r\n\x1a\n", headers={
            "X-Desk-Client": self.teacher.actor,
            "Content-Type": "Image/PNG ; parameter=value",
        })
        with self.teacher.http.open(request) as response:
            self.assertEqual(response.status, 201)
            self.assertRegex(json.load(response)["asset"], r"^[a-f0-9]{64}$")

    def test_new_object_types_and_validation(self):
        highlighter = {"type": "stroke", "points": [[1, 1], [10, 10]], "color": "#d97706", "width": 24, "opacity": 0.35}
        sized_text = {"type": "text", "x": 10, "y": 20, "text": "Формула", "color": "#17253d", "size": 34}
        arrow = {"type": "shape", "shape": "arrow", "x1": 0, "y1": 0, "x2": 100, "y2": 50, "color": "#275fe5", "width": 4}
        image = {"type": "image", "x": 5, "y": 5, "w": 120, "h": 80, "src": "data:image/png;base64,iVBORw0KGgo="}
        for val in (highlighter, sized_text, arrow, image):
            self.assertEqual(self.op(put(val))["status"], "applied")
        values = [o["value"] for o in self.sync()["objects"]]
        self.assertEqual(values[:3], [highlighter, sized_text, arrow])
        self.assertEqual({key: value for key, value in values[3].items() if key != "asset"},
                         {key: value for key, value in image.items() if key != "src"})
        self.assertRegex(values[3]["asset"], r"^[a-f0-9]{64}$")

        # SVG data URLs must be rejected
        bad_svg = {"type": "image", "x": 0, "y": 0, "w": 10, "h": 10, "src": "data:image/svg+xml;base64,PHN2Zz4="}
        self.assert_http(400, lambda: self.op(put(bad_svg)))

        # Shape live preview works
        shape_id = identity()
        self.teacher.call(self.path + "/preview", {"id": shape_id, "item": arrow})
        self.assertEqual(self.sync(self.guest)["previews"], [{"id": shape_id, "value": arrow}])

    def test_image_pinned_validation_persistence_and_undo_redo(self):
        src = "data:image/png;base64,iVBORw0KGgo="
        unpinned_op = put({"type": "image", "x": 10, "y": 20, "w": 120, "h": 80, "src": src})
        self.assertEqual(self.op(unpinned_op)["status"], "applied")
        stored_unpinned = self.sync()["objects"][0]
        self.assertNotIn("pinned", stored_unpinned["value"])
        asset = stored_unpinned["value"]["asset"]

        # Pin via ordinary revision-checked put with asset reference.
        pin_op = put({**stored_unpinned["value"], "pinned": True}, unpinned_op["object"], unpinned_op["id"])
        self.assertEqual(self.op(pin_op)["status"], "applied")
        self.assertEqual(self.op(put({**stored_unpinned["value"], "pinned": False}, unpinned_op["object"], unpinned_op["id"]))["status"], "conflict")
        stored_pinned = self.sync()["objects"][0]
        self.assertIs(stored_pinned["value"]["pinned"], True)

        # Undo and redo toggle pinned cleanly.
        undone = self.undo()
        self.assertEqual(undone["status"], "applied")
        self.assertNotIn("pinned", undone["change"]["value"])
        redone = self.redo()
        self.assertEqual(redone["status"], "applied")
        self.assertIs(redone["change"]["value"]["pinned"], True)

        # Explicit pinned=True with src and explicit pinned=False with asset are preserved; omitted stays omitted.
        src_pinned = put({"type": "image", "x": 30, "y": 40, "w": 100, "h": 60, "src": src, "pinned": True})
        asset_false = put({"type": "image", "x": 50, "y": 60, "w": 100, "h": 60, "asset": asset, "pinned": False})
        asset_omitted = put({"type": "image", "x": 70, "y": 80, "w": 100, "h": 60, "asset": asset})
        for op in (src_pinned, asset_false, asset_omitted):
            self.assertEqual(self.op(op)["status"], "applied")
        by_id = {item["id"]: item["value"] for item in self.sync()["objects"]}
        self.assertIs(by_id[src_pinned["object"]]["pinned"], True)
        self.assertIs(by_id[asset_false["object"]]["pinned"], False)
        self.assertNotIn("pinned", by_id[asset_omitted["object"]])

        # Non-boolean pinned values must be rejected with 400.
        for bad in (None, 1, 0, "true", "false", [], {}):
            self.assert_http(400, lambda bad=bad: self.op(put({"type": "image", "x": 0, "y": 0, "w": 50, "h": 50, "asset": asset, "pinned": bad})))
            self.assert_http(400, lambda bad=bad: self.op(put({"type": "image", "x": 0, "y": 0, "w": 50, "h": 50, "src": src, "pinned": bad})))

        # Pinned state persists across backup and restore.
        restored_path = self.directory / "pinned-restored" / "desk.sqlite3"
        backup(self.database, restored_path)
        with serve(restored_path) as restored:
            teacher = Client(restored)
            teacher.call("/api/login", {"password": PASSWORD})
            restored_by_id = {item["id"]: item["value"] for item in teacher.call(self.path + "/sync")["objects"]}
            self.assertIs(restored_by_id[unpinned_op["object"]]["pinned"], True)
            self.assertIs(restored_by_id[src_pinned["object"]]["pinned"], True)
            self.assertIs(restored_by_id[asset_false["object"]]["pinned"], False)
            self.assertNotIn("pinned", restored_by_id[asset_omitted["object"]])

    def test_presence_cursors_laser_follow_and_saved_view(self):
        box = {"left": 100, "top": 200, "right": 900, "bottom": 700}
        follow_id = identity()
        self.teacher.call(self.path + "/presence", {
            "cursor": [150, 250],
            "laser": [[150, 250], [180, 260]],
            "follow": {"id": follow_id, **box},
        })
        state = self.sync(self.guest)
        self.assertEqual(state["cursors"], [{"role": "teacher", "point": [150, 250]}])
        self.assertEqual(state["lasers"], [{"role": "teacher", "points": [[150, 250], [180, 260]]}])
        self.assertEqual(state["follow"], {"id": follow_id, **box})
        self.assertEqual(state["view"], box)
        self.assert_http(403, lambda: self.guest.call(self.path + "/presence", {"follow": {"id": identity(), **box}}))

    def test_grid_setting_syncs_and_persists(self):
        self.assertEqual(self.sync()["grid"], "dots")
        self.assert_http(403, lambda: self.guest.call(self.path + "/grid", {"grid": "grid"}))
        self.assert_http(400, lambda: self.teacher.call(self.path + "/grid", {"grid": "invalid"}))
        self.assertEqual(self.teacher.call(self.path + "/grid", {"grid": "grid"})["grid"], "grid")
        self.assertEqual(self.sync(self.guest)["grid"], "grid")

    def test_delete_board(self):
        self.assert_http(403, lambda: self.guest.call(self.path + "/delete", {}))
        self.teacher.call(self.path + "/delete", {})
        self.assertEqual(self.teacher.call("/api/boards")["boards"], [])
        self.assert_http(404, lambda: self.sync(self.teacher))
        self.assert_http(403, lambda: self.sync(self.guest))

    def test_guest_links_crud_scope_mode_and_isolated_revocation(self):
        other_board = self.teacher.call("/api/boards", {"title": "Другая доска"})["id"]
        other_lesson = self.teacher.call(f"/api/boards/{other_board}/lessons", {
            "title": "Чужое занятие", "day": "2026-12-10",
        })["id"]
        lesson1 = self.teacher.call(self.path + "/lessons", {"title": "Дроби", "day": "2026-12-11"})["id"]
        lesson2 = self.teacher.call(self.path + "/lessons", {"title": "Уравнения", "day": "2026-12-12"})["id"]
        l1_path = "/api/boards/" + lesson1
        l2_path = "/api/boards/" + lesson2

        # Upload an image asset on lesson1 and root so viewers can fetch existing assets.
        png_bytes = (
            b"\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR\x00\x00\x00\x01\x00\x00\x00\x01"
            b"\x08\x02\x00\x00\x00\x90wS\xde\x00\x00\x00\x0cIDATx\x9cc\xf8\xcf\xc0"
            b"\x00\x00\x03\x01\x01\x00\x18\xdd\x8d\xb0\x00\x00\x00\x00IEND\xaeB`\x82"
        )

        def upload_asset(client, board_path):
            headers = {"X-Desk-Client": client.actor, "Content-Type": "image/png"}
            if client.token:
                headers["Authorization"] = "Bearer " + client.token
            req = Request(self.base + board_path + "/assets", data=png_bytes, headers=headers)
            with client.http.open(req, timeout=5) as response:
                return json.load(response)["asset"]

        def fetch_asset(client, board_path, asset_id):
            headers = {"X-Desk-Client": client.actor}
            if client.token:
                headers["Authorization"] = "Bearer " + client.token
            req = Request(self.base + board_path + "/assets/" + asset_id, headers=headers)
            with client.http.open(req, timeout=5) as response:
                return response.read()

        root_asset = upload_asset(self.teacher, self.path)
        l1_asset = upload_asset(self.teacher, l1_path)

        # GET /invite is teacher-only and lists the default board/edit link.
        self.assert_http(403, lambda: self.guest.call(self.path + "/invite"))
        initial_links = self.teacher.call(self.path + "/invite")["links"]
        self.assertEqual(initial_links, [{
            "id": "default", "scope": "board", "lesson": None, "mode": "edit", "token": self.token,
        }])

        # Invalid create/rotate/revoke payloads are rejected.
        for bad in (
            {"action": "create", "scope": "board", "lesson": lesson1, "mode": "view"},
            {"action": "create", "scope": "lesson", "lesson": None, "mode": "view"},
            {"action": "create", "scope": "lesson", "lesson": self.board, "mode": "view"},
            {"action": "create", "scope": "lesson", "lesson": other_lesson, "mode": "view"},
            {"action": "create", "scope": "invalid", "mode": "view"},
            {"action": "create", "scope": "board", "mode": "admin"},
            {"action": "unknown"},
            {"extra": 1},
        ):
            self.assert_http(400, lambda payload=bad: self.teacher.call(self.path + "/invite", payload))
        self.assert_http(404, lambda: self.teacher.call(self.path + "/invite", {"action": "rotate", "id": identity()}))
        self.assert_http(404, lambda: self.teacher.call(self.path + "/invite", {"action": "revoke", "id": identity()}))

        # Create all 3 additional combinations: board/view, lesson/edit, lesson/view.
        board_view = self.teacher.call(self.path + "/invite", {
            "action": "create", "scope": "board", "lesson": None, "mode": "view",
        })["link"]
        lesson_edit = self.teacher.call(self.path + "/invite", {
            "action": "create", "scope": "lesson", "lesson": lesson1, "mode": "edit",
        })["link"]
        lesson_view = self.teacher.call(self.path + "/invite", {
            "action": "create", "scope": "lesson", "lesson": lesson1, "mode": "view",
        })["link"]
        self.assertEqual(len(self.teacher.call(self.path + "/invite")["links"]), 4)

        bv_client = Client(self.base, board_view["token"])
        le_client = Client(self.base, lesson_edit["token"])
        lv_client = Client(self.base, lesson_view["token"])

        # Verify scope & mode exposed in guest sync states.
        self.assertEqual((self.sync(self.guest)["scope"], self.sync(self.guest)["mode"]), ("board", "edit"))
        bv_state = bv_client.call(self.path + "/sync")
        self.assertEqual((bv_state["scope"], bv_state["mode"]), ("board", "view"))
        self.assertEqual((bv_client.call(l1_path + "/sync")["scope"], bv_client.call(l1_path + "/sync")["mode"]), ("board", "view"))
        le_state = le_client.call(l1_path + "/sync")
        self.assertEqual((le_state["scope"], le_state["mode"]), ("lesson", "edit"))
        lv_state = lv_client.call(l1_path + "/sync")
        self.assertEqual((lv_state["scope"], lv_state["mode"]), ("lesson", "view"))

        # Lesson-only links filter GET /lessons to ONLY that lesson and reject root, sibling, and future lessons.
        self.assertEqual([item["id"] for item in le_client.call(l1_path + "/lessons")["lessons"]], [lesson1])
        self.assertEqual([item["id"] for item in lv_client.call(l1_path + "/lessons")["lessons"]], [lesson1])
        future_lesson = self.teacher.call(self.path + "/lessons", {"title": "Будущий урок", "day": "2026-12-13"})["id"]
        future_path = "/api/boards/" + future_lesson
        unrelated_paths = (f"/api/boards/{other_board}", f"/api/boards/{other_lesson}", f"/api/boards/{identity()}")
        for client in (le_client, lv_client):
            for forbidden in (self.path, l2_path, future_path):
                self.assert_http(403, lambda c=client, p=forbidden: c.call(p + "/sync"), code="scope_denied")
                self.assert_http(403, lambda c=client, p=forbidden: c.call(p + "/lessons"), code="scope_denied")
                self.assert_http(403, lambda c=client, p=forbidden: c.call(p + "/operation", put(stroke())), code="scope_denied")
                self.assert_http(403, lambda c=client, p=forbidden: c.call(p + "/preview", {"id": identity(), "item": stroke()}), code="scope_denied")
                self.assert_http(403, lambda c=client, p=forbidden: c.call(p + "/presence", {"cursor": [1, 2]}), code="scope_denied")
            self.assert_http(403, lambda c=client: fetch_asset(c, self.path, root_asset), code="scope_denied")
            self.assert_http(403, lambda c=client: upload_asset(c, self.path), code="scope_denied")
        for client in (self.guest, bv_client, le_client, lv_client):
            for forbidden in unrelated_paths:
                self.assert_http(403, lambda c=client, p=forbidden: c.call(p + "/sync"), code="scope_denied")

        # Lesson-only edit link CAN write on lesson1, and board/view can read future lessons.
        self.assertEqual(le_client.call(l1_path + "/operation", put(stroke("#14795c")))["status"], "applied")
        self.assertEqual(bv_client.call(future_path + "/sync")["objects"], [])

        # View-only links reject writes, previews, asset uploads, and persisted presence before side effects.
        box = {"left": 10, "top": 20, "right": 500, "bottom": 400}
        for client, bpath, existing_asset in ((bv_client, self.path, root_asset), (lv_client, l1_path, l1_asset)):
            before_count = len(self.teacher.call(bpath + "/sync")["objects"])
            self.assert_http(403, lambda c=client, p=bpath: c.call(p + "/operation", put(stroke())))
            self.assert_http(403, lambda c=client, p=bpath: c.call(p + "/operation", {"id": identity(), "kind": "undo"}))
            self.assert_http(403, lambda c=client, p=bpath: c.call(p + "/preview", {"id": identity(), "item": stroke()}))
            self.assert_http(403, lambda c=client, p=bpath: upload_asset(c, p))
            self.assert_http(403, lambda c=client, p=bpath: c.call(p + "/presence", {"cursor": [99, 99], "save_view": box}))
            self.assert_http(403, lambda c=client, p=bpath: c.call(p + "/presence", {
                "cursor": [88, 88], "follow": {"id": identity(), **box},
            }))
            teacher_check = self.teacher.call(bpath + "/sync")
            self.assertEqual(len(teacher_check["objects"]), before_count)
            self.assertEqual(teacher_check["previews"], [])
            self.assertNotIn("view", teacher_check)
            self.assertEqual(teacher_check["cursors"], [])
            # Allowed read-only operations: asset GET and ephemeral cursor/laser presence.
            self.assertEqual(fetch_asset(client, bpath, existing_asset), png_bytes)
            client.call(bpath + "/presence", {"cursor": [15, 25], "laser": [[15, 25], [30, 40]]})
            live = self.teacher.call(bpath + "/sync")
            self.assertEqual(live["cursors"], [{"role": "guest", "point": [15, 25]}])
            self.assertEqual(live["lasers"], [{"role": "guest", "points": [[15, 25], [30, 40]]}])

        # Blocked HTTP long-poll wakes immediately with 403 on targeted revocation, while unrelated link survives.
        lv_init = lv_client.call(l1_path + "/sync")
        le_init = le_client.call(l1_path + "/sync")
        lv_wait_url = l1_path + f"/sync?after={lv_init['cursor']}&live={lv_init['live']}"
        le_wait_url = l1_path + f"/sync?after={le_init['cursor']}&live={le_init['live']}"
        with ThreadPoolExecutor(max_workers=2) as pool:
            lv_future = pool.submit(lv_client.call, lv_wait_url)
            le_future = pool.submit(le_client.call, le_wait_url)
            time.sleep(0.05)
            self.teacher.call(self.path + "/invite", {"action": "revoke", "id": lesson_view["id"]})
            self.assert_http(403, lambda: lv_future.result(timeout=2), code="link_revoked")
            self.assertEqual(le_future.result(timeout=2)["scope"], "lesson")

        # Rotating one extra link invalidates only its old token; default and other links survive.
        rotated = self.teacher.call(self.path + "/invite", {"action": "rotate", "id": board_view["id"]})["link"]
        self.assert_http(403, lambda: bv_client.call(self.path + "/sync"), code="link_revoked")
        self.assertEqual(Client(self.base, rotated["token"]).call(self.path + "/sync")["mode"], "view")
        self.assertEqual(self.sync(self.guest)["scope"], "board")
        self.assertEqual(le_client.call(l1_path + "/sync")["scope"], "lesson")

        # Revoking default rotates root invite while extra links survive.
        revoked_default = self.teacher.call(self.path + "/invite", {"action": "revoke", "id": "default"})
        self.assertNotEqual(revoked_default["invite"], self.token)
        self.assert_http(403, lambda: self.sync(self.guest), code="link_revoked")
        self.assert_http(403, lambda: self.guest.call(unrelated_paths[0] + "/sync"), code="link_revoked")
        self.assertEqual(Client(self.base, revoked_default["invite"]).call(self.path + "/sync")["scope"], "board")
        self.assertEqual(le_client.call(l1_path + "/sync")["scope"], "lesson")

    def test_atomic_image_batch_invalid_asset_rollback_pin_and_undo_redo(self):
        def upload_png(tag):
            raw = b"\x89PNG\r\n\x1a\n" + tag
            request = Request(self.base + self.path + "/assets", data=raw, headers={
                "X-Desk-Client": self.teacher.actor,
                "Content-Type": "image/png",
            })
            with self.teacher.http.open(request, timeout=5) as response:
                self.assertEqual(response.status, 201)
                return json.load(response)["asset"]

        assets = [upload_png(f"page-{i}".encode()) for i in (1, 3, 4)]
        self.assertEqual(len(set(assets)), 3)

        ids = [identity() for _ in range(3)]
        import_batch = {
            "id": identity(),
            "kind": "batch",
            "ops": [
                {
                    "kind": "put",
                    "object": ids[i],
                    "expected": None,
                    "value": {
                        "type": "image",
                        "x": 100,
                        "y": 50 + i * 640,
                        "w": 420,
                        "h": 600,
                        "asset": assets[i],
                        "pinned": True,
                    },
                }
                for i in range(3)
            ],
        }
        applied = self.op(import_batch)
        self.assertEqual(applied["status"], "applied")
        self.assertEqual(len(applied["changes"]), 3)

        for client in (self.teacher, self.guest):
            objs = self.sync(client)["objects"]
            self.assertEqual([o["id"] for o in objs], ids)
            self.assertEqual([o["value"]["asset"] for o in objs], assets)
            self.assertTrue(all(o["value"].get("pinned") is True for o in objs))

        # Invalid asset in a batch must roll back both objects and any inline src uploaded earlier in the same batch.
        with closing(sqlite3.connect(self.database)) as db:
            assets_before = {row[0] for row in db.execute("SELECT id FROM board_assets WHERE board=?", (self.board,))}
        fresh_src = "data:image/png;base64," + base64.b64encode(b"\x89PNG\r\n\x1a\nfresh-rollback").decode()
        bad_asset_batch = {
            "id": identity(),
            "kind": "batch",
            "ops": [
                {"kind": "put", "object": identity(), "expected": None,
                 "value": {"type": "image", "x": 0, "y": 0, "w": 100, "h": 100, "src": fresh_src, "pinned": True}},
                {"kind": "put", "object": identity(), "expected": None,
                 "value": {"type": "image", "x": 0, "y": 140, "w": 100, "h": 100, "asset": "0" * 64}},
            ],
        }
        self.assert_http(400, lambda: self.op(bad_asset_batch))
        self.assertEqual([o["id"] for o in self.sync()["objects"]], ids)
        with closing(sqlite3.connect(self.database)) as db:
            assets_after = {row[0] for row in db.execute("SELECT id FROM board_assets WHERE board=?", (self.board,))}
        self.assertEqual(assets_after, assets_before)

        # Invalid pinned field in a batch must also reject atomically.
        bad_pin_batch = {
            "id": identity(),
            "kind": "batch",
            "ops": [
                {"kind": "put", "object": identity(), "expected": None,
                 "value": {"type": "image", "x": 0, "y": 0, "w": 100, "h": 100, "asset": assets[0]}},
                {"kind": "put", "object": identity(), "expected": None,
                 "value": {"type": "image", "x": 0, "y": 140, "w": 100, "h": 100, "asset": assets[1], "pinned": "yes"}},
            ],
        }
        self.assert_http(400, lambda: self.op(bad_pin_batch))
        self.assertEqual([o["id"] for o in self.sync()["objects"]], ids)

        # Single undo/redo removes and restores the entire image batch with pinned state intact.
        undone = self.undo()
        self.assertEqual(undone["status"], "applied")
        self.assertEqual(len(undone["changes"]), 3)
        self.assertEqual(self.sync()["objects"], [])
        self.assertEqual(self.sync(self.guest)["objects"], [])

        redone = self.redo()
        self.assertEqual(redone["status"], "applied")
        self.assertEqual(len(redone["changes"]), 3)
        restored_objs = self.sync()["objects"]
        self.assertEqual([o["id"] for o in restored_objs], ids)
        self.assertEqual([o["value"]["asset"] for o in restored_objs], assets)
        self.assertTrue(all(o["value"].get("pinned") is True for o in restored_objs))

        # Pinned batch survives backup and restore.
        restored_path = self.directory / "batch-restored" / "desk.sqlite3"
        backup(self.database, restored_path)
        with serve(restored_path) as restored:
            teacher = Client(restored)
            teacher.call("/api/login", {"password": PASSWORD})
            objs = teacher.call(self.path + "/sync")["objects"]
            self.assertEqual([o["id"] for o in objs], ids)
            self.assertEqual([o["value"]["asset"] for o in objs], assets)
            self.assertTrue(all(o["value"].get("pinned") is True for o in objs))

    def test_static_pdf_notes_and_sw_cache(self):
        with self.teacher.http.open(self.base + "/pdf-notes.js", timeout=5) as response:
            self.assertEqual(response.status, 200)
            self.assertIn("text/javascript", response.headers["Content-Type"])
            self.assertIn(b"exportNotesPdf", response.read())
        with self.teacher.http.open(self.base + "/sw.js", timeout=5) as response:
            self.assertEqual(response.status, 200)
            sw = response.read().decode("utf-8")
            self.assertIn('"/pdf-notes.js"', sw)
            self.assertNotIn("desk-shell-v23", sw)


if __name__ == "__main__":
    unittest.main()
