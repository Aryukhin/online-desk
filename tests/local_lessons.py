"""Measure saved strokes across independent boards on a temporary local server."""
import json
import tempfile
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from statistics import median, quantiles
from threading import Barrier

from websockets.sync.client import connect

from tests.asgi_server import serve
from tests.test_desk import Client, PASSWORD, identity, put, stroke
from tests.test_socket import receive, send, state

STROKES = 20


def lesson(base, path, cookies, invite, ready):
    url = base.replace("http://", "ws://", 1) + path + "/ws"
    with connect(url, origin=base, additional_headers={"Cookie": cookies}) as teacher, connect(url, origin=base) as guest:
        send(teacher, "hello", role="teacher", client=identity())
        state(teacher)
        send(guest, "hello", role="guest", client=identity(), invite=invite)
        state(guest)
        ready.wait(timeout=8)
        committed, visible = [], []
        for _ in range(STROKES):
            operation = put(stroke())
            reply = identity()
            started = time.monotonic()
            send(teacher, "operation", data=operation, reply=reply)
            ack = receive(teacher, lambda item: item.get("reply") == reply)
            assert ack["result"]["status"] == "applied"
            committed.append((time.monotonic() - started) * 1000)
            state(guest, lambda frame: any(event["id"] == operation["id"] for event in frame["state"].get("events", [])))
            visible.append((time.monotonic() - started) * 1000)
        return committed, visible


def measure(base, count):
    teacher = Client(base)
    teacher.call("/api/login", {"password": PASSWORD})
    cookies = "; ".join(f"{cookie.name}={cookie.value}" for cookie in teacher.cookies)
    boards = []
    for number in range(count):
        path = "/api/boards/" + teacher.call("/api/boards", {"title": f"Тестовый урок {number + 1}"})["id"]
        boards.append((path, teacher.call(path + "/sync")["invite"]))
    barrier = Barrier(count)
    with ThreadPoolExecutor(max_workers=count) as pool:
        results = [pool.submit(lesson, base, path, cookies, invite, barrier) for path, invite in boards]
        samples = [future.result(timeout=30) for future in results]
    for path, _ in boards:
        assert len(teacher.call(path + "/sync")["objects"]) == STROKES
    report = {"lessons": count, "strokes": count * STROKES}
    for index, name in enumerate(("commit", "peer_visible")):
        readings = [sample for lesson_samples in samples for sample in lesson_samples[index]]
        report[name] = {"median_ms": round(median(readings), 1), "p95_ms": round(quantiles(readings, n=20)[18], 1)}
    return report


def main():
    with tempfile.TemporaryDirectory() as directory, serve(Path(directory) / "lessons.sqlite3", PASSWORD) as base:
        for count in (1, 3, 5):
            print(json.dumps(measure(base, count)))


if __name__ == "__main__":
    main()
