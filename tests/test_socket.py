import asyncio
import json
import sqlite3
import tempfile
import threading
import time
import unittest
from contextlib import closing, contextmanager
from pathlib import Path
from unittest.mock import patch

from websockets.exceptions import ConnectionClosed, InvalidStatus
from websockets.sync.client import connect

import desk.web
from desk.__main__ import backup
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
        self.directory = Path(temporary.name)
        self.database = self.directory / "desk.sqlite3"
        self.base = self.enterContext(serve(self.database, PASSWORD))
        self.teacher = Client(self.base)
        self.teacher.call("/api/login", {"password": PASSWORD})
        self.board = self.teacher.call("/api/boards", {"title": "Урок"})["id"]
        self.path = "/api/boards/" + self.board
        self.invite = self.teacher.call(self.path + "/sync")["invite"]
        self.teacher.call(self.path + "/leave", {
            "role": "teacher", "client": self.teacher.actor, "connection": self.teacher.connection,
        })

    @contextmanager
    def open(self, role="teacher", client=None, path=None, invite=None, hello=None, base=None, **options):
        cookies = "; ".join(f"{cookie.name}={cookie.value}" for cookie in client.cookies) if client else ""
        target_base = base or self.base
        target_path = path or self.path
        target_invite = self.invite if invite is None else invite
        with connect(
            target_base.replace("http://", "ws://", 1) + target_path + "/ws",
            origin=target_base, additional_headers=options.pop("additional_headers", {"Cookie": cookies}), **options,
        ) as ws:
            payload = dict(client=client.actor if client else identity(), role=role)
            if role == "guest":
                payload["invite"] = target_invite
            if hello:
                payload.update(hello)
            send(ws, "hello", **payload)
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

    def test_delta_resume_zero_empty_paginated_live_and_replay(self):
        box = {"left": 10, "top": 20, "right": 510, "bottom": 420}
        self.teacher.call(self.path + "/presence", {"save_view": box})

        # Initial snapshot at cursor 0 returns resume metadata.
        with self.open(client=self.teacher) as ws:
            initial = state(ws)["state"]
            self.assertEqual(initial["objects"], [])
            self.assertEqual(initial["cursor"], 0)
            self.assertEqual(initial["view"], box)
            token0 = initial["resume"]
            self.assertIsInstance(token0, str)
            self.assertTrue(token0)

        # Resume at cursor 0 when board is still at head returns empty events without objects/view.
        with self.open(client=self.teacher, hello={"cursor": 0, "resume": token0}) as ws:
            resumed = state(ws)["state"]
            self.assertNotIn("objects", resumed)
            self.assertNotIn("view", resumed)
            self.assertEqual(resumed["events"], [])
            self.assertEqual(resumed["cursor"], 0)
            self.assertEqual(resumed["resume"], token0)

        # Apply 2 ops while disconnected, then resume from 0 -> receives only events.
        op1 = put(stroke("#275fe5"))
        op2 = put(stroke("#14795c"))
        self.assertEqual(self.teacher.call(self.path + "/operation", op1)["status"], "applied")
        self.assertEqual(self.teacher.call(self.path + "/operation", op2)["status"], "applied")
        with self.open(client=self.teacher, hello={"cursor": 0, "resume": token0}) as ws:
            delta = state(ws)["state"]
            self.assertNotIn("objects", delta)
            self.assertNotIn("view", delta)
            self.assertEqual([ev["id"] for ev in delta["events"]], [op1["id"], op2["id"]])
            cursor2, token2 = delta["cursor"], delta["resume"]
            self.assertGreater(cursor2, 0)
            self.assertNotEqual(token2, token0)

        # Presence updates do not invalidate resume token; live preview/cursor/laser/follow/invite arrive on delta resume.
        follow_id = identity()
        preview_id = identity()
        preview_item = {**stroke("#c53947"), "points": [[5, 6], [15, 16]]}
        with self.open(client=self.teacher) as active_teacher:
            state(active_teacher)
            send(active_teacher, "preview", data={"id": preview_id, "item": preview_item})
            send(active_teacher, "presence", data={
                "cursor": [40, 50],
                "laser": [[40, 50], [60, 70]],
                "follow": {"id": follow_id, **box},
            })
            # Guest reconnects at head and receives empty events + live state.
            with self.open("guest", hello={"cursor": cursor2, "resume": token2}) as guest:
                frame = state(guest)
                self.assertNotIn("objects", frame["state"])
                self.assertNotIn("view", frame["state"])
                self.assertEqual(frame["state"]["events"], [])
                self.assertEqual(frame["state"]["participants"], 2)
                self.assertEqual(frame["preview"]["replace"], [{"id": preview_id, "value": preview_item}])
                self.assertEqual(frame["state"]["cursors"][0]["point"], [40, 50])
                self.assertEqual(frame["state"]["lasers"], [{"role": "teacher", "points": [[40, 50], [60, 70]]}])
                self.assertEqual(frame["state"]["follow"], {"id": follow_id, **box})
                self.assertNotIn("invite", frame["state"])
            # Teacher reconnects at head and receives invite alongside empty events.
            with self.open(client=self.teacher, hello={"cursor": cursor2, "resume": token2}) as teacher2:
                tstate = state(teacher2)["state"]
                self.assertNotIn("objects", tstate)
                self.assertEqual(tstate["events"], [])
                self.assertEqual(tstate["invite"], self.invite)

        # Paginated catch-up emits fresh resume tokens per page and never sends objects.
        ops = [put(stroke()) for _ in range(5)]
        for op in ops:
            self.assertEqual(self.teacher.call(self.path + "/operation", op)["status"], "applied")
        with patch("desk.web.EVENT_BATCH", 2), self.open(client=self.teacher, hello={"cursor": cursor2, "resume": token2}) as ws:
            page1 = state(ws)["state"]
            page2 = state(ws)["state"]
            page3 = state(ws)["state"]
            for page in (page1, page2, page3):
                self.assertNotIn("objects", page)
                self.assertNotIn("view", page)
            self.assertEqual([len(p["events"]) for p in (page1, page2, page3)], [2, 2, 1])
            self.assertEqual(
                [ev["id"] for p in (page1, page2, page3) for ev in p["events"]],
                [op["id"] for op in ops],
            )
            self.assertLess(page1["cursor"], page2["cursor"])
            self.assertLess(page2["cursor"], page3["cursor"])
            self.assertEqual(len({page1["resume"], page2["resume"], page3["resume"]}), 3)

        # Page 1's resume metadata can itself resume the remaining pages without a snapshot.
        with patch("desk.web.EVENT_BATCH", 2), self.open(client=self.teacher, hello={"cursor": page1["cursor"], "resume": page1["resume"]}) as ws:
            rem1 = state(ws)["state"]
            rem2 = state(ws)["state"]
            self.assertNotIn("objects", rem1)
            self.assertNotIn("objects", rem2)
            self.assertEqual([ev["id"] for ev in rem1["events"] + rem2["events"]], [op["id"] for op in ops[2:]])

        # Idempotent replay after delta reconnect preserves original ack without duplicating objects.
        with self.open(client=self.teacher, hello={"cursor": page2["cursor"], "resume": page2["resume"]}) as ws:
            tail = state(ws)["state"]
            self.assertNotIn("objects", tail)
            self.assertEqual([ev["id"] for ev in tail["events"]], [ops[-1]["id"]])
            send(ws, "operation", data=ops[-1], client=self.teacher.actor, reply=identity())
            ack = receive(ws, lambda f: f["type"] == "ack")["result"]
            self.assertEqual(ack["id"], ops[-1]["id"])
            self.assertEqual(ack["status"], "applied")
            self.assertEqual(len(self.teacher.call(self.path + "/sync")["objects"]), 7)

    def test_delta_resume_fallbacks_reset_delete_and_restore(self):
        box = {"left": 0, "top": 0, "right": 640, "bottom": 480}
        self.teacher.call(self.path + "/presence", {"save_view": box})
        with self.open(client=self.teacher) as ws:
            zero_state = state(ws)["state"]
            token0 = zero_state["resume"]
        op1 = put(stroke("#275fe5"))
        op2 = put(stroke("#c53947"))
        self.assertEqual(self.teacher.call(self.path + "/operation", op1)["status"], "applied")
        self.assertEqual(self.teacher.call(self.path + "/operation", op2)["status"], "applied")
        with self.open(client=self.teacher) as ws:
            snap = state(ws)["state"]
            cursor2, token2 = snap["cursor"], snap["resume"]

        # Foreign board token must fall back to full snapshot.
        other_board = self.teacher.call("/api/boards", {"title": "Чужая"})["id"]
        other_path = "/api/boards/" + other_board
        self.assertEqual(self.teacher.call(other_path + "/operation", put(stroke()))["status"], "applied")
        with self.open(client=self.teacher, path=other_path) as ws:
            other_snap = state(ws)["state"]

        invalid_hellos = [
            {"cursor": cursor2},
            {"resume": token2},
            {"cursor": True, "resume": token2},
            {"cursor": False, "resume": token0},
            {"cursor": -1, "resume": token0},
            {"cursor": str(cursor2), "resume": token2},
            {"cursor": cursor2 + 0.5, "resume": token2},
            {"cursor": None, "resume": token2},
            {"cursor": cursor2, "resume": ""},
            {"cursor": cursor2, "resume": "wrong-token"},
            {"cursor": cursor2, "resume": "токен-не-ascii"},
            {"cursor": cursor2, "resume": "а" * 64},
            {"cursor": cursor2, "resume": token2.upper()},
            {"cursor": cursor2, "resume": 12345},
            {"cursor": cursor2 + 1, "resume": token2},
            {"cursor": other_snap["cursor"], "resume": other_snap["resume"]},
        ]
        for bad_hello in invalid_hellos:
            with self.subTest(bad_hello=bad_hello), self.open(client=self.teacher, hello=bad_hello) as ws:
                fallback = state(ws)["state"]
                self.assertIn("objects", fallback)
                self.assertEqual(len(fallback["objects"]), 2)
                self.assertEqual(fallback["view"], box)
                self.assertNotIn("events", fallback)

        # Resetting board history and objects to empty must invalidate the pre-reset cursor-0 token.
        with closing(sqlite3.connect(self.database)) as db, db:
            db.execute("DELETE FROM operations WHERE board=?", (self.board,))
            db.execute("DELETE FROM objects WHERE board=?", (self.board,))
        with self.open(client=self.teacher, hello={"cursor": 0, "resume": token0}) as ws:
            empty_reset = state(ws)["state"]
            self.assertIn("objects", empty_reset)
            self.assertEqual(empty_reset["objects"], [])
            self.assertEqual(empty_reset["view"], box)
            self.assertNotIn("events", empty_reset)
            reset_token0 = empty_reset["resume"]
            self.assertNotEqual(reset_token0, token0)
        with self.open(client=self.teacher, hello={"cursor": 0, "resume": reset_token0}) as ws:
            resumed_empty = state(ws)["state"]
            self.assertNotIn("objects", resumed_empty)
            self.assertEqual(resumed_empty["events"], [])

        # Reused sequence numbers after board reset must be detected (for both cursor 0 and non-zero cursors).
        op3 = put(stroke("#275fe5"))
        op4 = put(stroke("#c53947"))
        self.assertEqual(self.teacher.call(self.path + "/operation", op3)["status"], "applied")
        self.assertEqual(self.teacher.call(self.path + "/operation", op4)["status"], "applied")
        with self.open(client=self.teacher) as ws:
            snap2 = state(ws)["state"]
            cursor4, token4 = snap2["cursor"], snap2["resume"]
        replacement = put(stroke("#14795c"))
        with closing(sqlite3.connect(self.database)) as db, db:
            db.execute("DELETE FROM operations WHERE board=?", (self.board,))
            db.execute("DELETE FROM objects WHERE board=?", (self.board,))
            db.execute(
                "INSERT INTO operations (seq,board,id,actor,kind,status,target,after) VALUES (?,?,?,?,?,?,?,?)",
                (cursor4, self.board, replacement["id"], "teacher:" + self.teacher.actor, "put", "applied",
                 replacement["object"], encode({"id": replacement["object"], "revision": replacement["id"],
                                                "source": replacement["id"], "position": cursor4, "value": replacement["value"]})),
            )
            db.execute(
                "INSERT INTO objects (board,id,revision,source,position,value) VALUES (?,?,?,?,?,?)",
                (self.board, replacement["object"], replacement["id"], replacement["id"], cursor4, encode(replacement["value"])),
            )
        for stale_hello in ({"cursor": 0, "resume": reset_token0}, {"cursor": cursor4, "resume": token4}):
            with self.subTest(stale_hello=stale_hello), self.open(client=self.teacher, hello=stale_hello) as ws:
                reset_state = state(ws)["state"]
                self.assertIn("objects", reset_state)
                self.assertEqual([obj["id"] for obj in reset_state["objects"]], [replacement["object"]])
                self.assertEqual(reset_state["view"], box)
                self.assertNotIn("events", reset_state)
                fresh_cursor, fresh_token = reset_state["cursor"], reset_state["resume"]

        # Backup + restore into a new server instance invalidates previous resume tokens (new live_version).
        restored_db = self.directory / "restored.sqlite3"
        backup(self.database, restored_db)
        with serve(restored_db, PASSWORD) as restored_base:
            restored_teacher = Client(restored_base)
            restored_teacher.call("/api/login", {"password": PASSWORD})
            with self.open(client=restored_teacher, base=restored_base, hello={"cursor": fresh_cursor, "resume": fresh_token}) as ws:
                restored_state = state(ws)["state"]
                self.assertIn("objects", restored_state)
                self.assertEqual([obj["id"] for obj in restored_state["objects"]], [replacement["object"]])
                self.assertEqual(restored_state["view"], box)

        # Deleted board retains access errors (404 teacher / 403 guest); recreating with same ID rotates generation.
        ephemeral_id = self.teacher.call("/api/boards", {"title": "Удаляемая"})["id"]
        ephemeral_path = "/api/boards/" + ephemeral_id
        with self.open(client=self.teacher, path=ephemeral_path) as ws:
            ephemeral_state = state(ws)["state"]
            ephemeral_invite = ephemeral_state["invite"]
            ephemeral_token0 = ephemeral_state["resume"]
        with self.open(client=self.teacher, path=ephemeral_path, hello={"cursor": 0, "resume": ephemeral_token0}) as ws:
            self.assertNotIn("objects", state(ws)["state"])
        self.teacher.call(ephemeral_path + "/delete", {})
        with self.open(client=self.teacher, path=ephemeral_path, hello={"cursor": 0, "resume": ephemeral_token0}) as ws:
            self.assertEqual(receive(ws, lambda f: f["type"] == "error")["status"], 404)
        with self.open("guest", invite=ephemeral_invite, path=ephemeral_path, hello={"cursor": 0, "resume": ephemeral_token0}) as ws:
            self.assertEqual(receive(ws, lambda f: f["type"] == "error")["status"], 403)

        with closing(sqlite3.connect(self.database)) as db, db:
            db.execute("INSERT INTO boards VALUES (?,?,?,?)", (ephemeral_id, "Пересозданная", ephemeral_invite, int(time.time() * 1000)))
        with self.open(client=self.teacher, path=ephemeral_path, hello={"cursor": 0, "resume": ephemeral_token0}) as ws:
            recreated = state(ws)["state"]
            self.assertIn("objects", recreated)
            self.assertEqual(recreated["objects"], [])
            self.assertNotIn("events", recreated)

    def test_open_socket_forces_snapshot_after_reset_reusing_sequence(self):
        box = {"left": 10, "top": 20, "right": 510, "bottom": 320}
        self.teacher.call(self.path + "/presence", {"save_view": box})
        initial_op = put(stroke("#275fe5"))
        self.assertEqual(self.teacher.call(self.path + "/operation", initial_op)["status"], "applied")

        def replace_with_same_seq(seq, replacement):
            with closing(sqlite3.connect(self.database)) as db, db:
                db.execute("DELETE FROM operations WHERE board=?", (self.board,))
                db.execute("DELETE FROM objects WHERE board=?", (self.board,))
                db.execute(
                    "INSERT INTO operations (seq,board,id,actor,kind,status,target,after) VALUES (?,?,?,?,?,?,?,?)",
                    (seq, self.board, replacement["id"], "teacher:" + self.teacher.actor, "put", "applied",
                     replacement["object"], encode({"id": replacement["object"], "revision": replacement["id"],
                                                    "source": replacement["id"], "position": seq, "value": replacement["value"]})),
                )
                db.execute(
                    "INSERT INTO objects (board,id,revision,source,position,value) VALUES (?,?,?,?,?,?)",
                    (self.board, replacement["object"], replacement["id"], replacement["id"], seq, encode(replacement["value"])),
                )

        with self.open(client=self.teacher) as ws:
            opened = state(ws)["state"]
            seq = opened["cursor"]
            stale_token = opened["resume"]
            self.assertEqual([obj["id"] for obj in opened["objects"]], [initial_op["object"]])

            # Case 1: The open socket itself is the first to publish after a reset reusing seq.
            replacement_1 = put(stroke("#14795c"))
            replace_with_same_seq(seq, replacement_1)
            self.teacher.call(self.path + "/grid", {"grid": "dots"})
            forced_1 = state(ws)["state"]
            self.assertIn("objects", forced_1)
            self.assertNotIn("events", forced_1)
            self.assertEqual([obj["id"] for obj in forced_1["objects"]], [replacement_1["object"]])
            self.assertEqual(forced_1["view"], box)
            self.assertEqual(forced_1["cursor"], seq)
            self.assertNotEqual(forced_1["resume"], stale_token)
            token_1 = forced_1["resume"]

            # Case 2: Another socket observes the reset and rotates generation before the open socket publishes.
            replacement_2 = put(stroke("#c53947"))
            replace_with_same_seq(seq, replacement_2)
            with self.open(client=self.teacher) as second:
                second_state = state(second)["state"]
                self.assertIn("objects", second_state)
                self.assertEqual([obj["id"] for obj in second_state["objects"]], [replacement_2["object"]])
                forced_2 = state(ws)["state"]
                self.assertIn("objects", forced_2)
                self.assertNotIn("events", forced_2)
                self.assertEqual([obj["id"] for obj in forced_2["objects"]], [replacement_2["object"]])
                self.assertEqual(forced_2["view"], box)
                self.assertEqual(forced_2["cursor"], seq)
                self.assertNotEqual(forced_2["resume"], token_1)
                fresh_token = forced_2["resume"]

        # Reconnecting with pre-reset tokens falls back to a full snapshot; fresh post-snapshot token resumes via delta.
        for old_token in (stale_token, token_1):
            with self.subTest(old_token=old_token), self.open(client=self.teacher, hello={"cursor": seq, "resume": old_token}) as ws:
                fallback = state(ws)["state"]
                self.assertIn("objects", fallback)
                self.assertEqual([obj["id"] for obj in fallback["objects"]], [replacement_2["object"]])
                self.assertEqual(fallback["view"], box)
        with self.open(client=self.teacher, hello={"cursor": seq, "resume": fresh_token}) as ws:
            resumed = state(ws)["state"]
            self.assertNotIn("objects", resumed)
            self.assertEqual(resumed["events"], [])
            self.assertEqual(resumed["cursor"], seq)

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
