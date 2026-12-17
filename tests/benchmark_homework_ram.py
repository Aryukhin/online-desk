"""Repeatable local peak-RAM benchmark: concurrent streaming homework uploads + live board strokes."""
import argparse
import http.client
import json
import os
import socket
import subprocess
import sys
import tempfile
import threading
import time
import uuid
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from urllib.parse import quote, urlsplit

from websockets.sync.client import connect

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from tests.test_desk import Client, PASSWORD, identity, put, stroke

CHUNK = 64 * 1024


def build_valid_pdf(path: Path, target_bytes: int) -> int:
    """Create a syntactically valid PDF of approximately target_bytes on disk."""
    header = b"%PDF-1.4\n"
    obj1 = b"1 0 obj\n<< /Type /Catalog /Pages 2 0 R >>\nendobj\n"
    obj2 = b"2 0 obj\n<< /Type /Pages /Kids [3 0 R] /Count 1 >>\nendobj\n"
    obj3 = b"3 0 obj\n<< /Type /Page /Parent 2 0 R /MediaBox [0 0 200 200] /Contents 4 0 R >>\nendobj\n"
    pad_len = max(64, target_bytes - 512)
    stream_head = f"4 0 obj\n<< /Length {pad_len} >>\nstream\n".encode("ascii")
    stream_tail = b"\nendstream\nendobj\n"

    offsets = []
    pos = 0
    with path.open("wb") as out:
        out.write(header)
        pos += len(header)
        for obj in (obj1, obj2, obj3):
            offsets.append(pos)
            out.write(obj)
            pos += len(obj)
        offsets.append(pos)
        out.write(stream_head)
        pos += len(stream_head)
        block = (b"% " + b"A" * 61 + b"\n") * 1024  # 64 KiB
        remaining = pad_len
        while remaining > 0:
            chunk = block[:min(remaining, len(block))]
            out.write(chunk)
            pos += len(chunk)
            remaining -= len(chunk)
        out.write(stream_tail)
        pos += len(stream_tail)

        xref_offset = pos
        out.write(b"xref\n0 5\n0000000000 65535 f \n")
        for off in offsets:
            out.write(f"{off:010d} 00000 n \n".encode("ascii"))
        out.write(f"trailer\n<< /Size 5 /Root 1 0 R >>\nstartxref\n{xref_offset}\n%%EOF\n".encode("ascii"))
    return path.stat().st_size


def sample_rss_kib(pid: int) -> int | None:
    proc_status = Path(f"/proc/{pid}/status")
    if proc_status.is_file():
        for line in proc_status.read_text().splitlines():
            if line.startswith("VmRSS:"):
                parts = line.split()
                if len(parts) >= 2 and parts[1].isdigit():
                    return int(parts[1])
    result = subprocess.run(
        ["ps", "-o", "rss=", "-p", str(pid)],
        capture_output=True, text=True, check=False,
    )
    text = result.stdout.strip()
    return int(text) if text.isdigit() else None


def find_free_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


def start_isolated_server(db_path: Path, port: int, max_docs: int, max_file_bytes: int) -> subprocess.Popen:
    base_keys = ("PATH", "HOME", "TMPDIR", "TEMP", "TMP", "LANG", "LC_ALL", "SYSTEMROOT")
    env = {key: os.environ[key] for key in base_keys if key in os.environ}
    env.update({
        "DESK_DB": str(db_path),
        "DESK_PASSWORD": PASSWORD,
        "DESK_HOMEWORK_MAX_FILE": str(max(max_file_bytes, 10 * 1024 * 1024)),
        "DESK_HOMEWORK_MAX_DOCUMENTS": str(max(max_docs + 2, 10)),
        "DESK_HOMEWORK_MAX_TOTAL": str(max(256 * 1024 * 1024, (max_docs + 2) * max_file_bytes)),
        "DESK_HOMEWORK_DISK_RESERVE": str(128 * 1024 * 1024),
        "PYTHONPATH": str(ROOT),
    })
    proc = subprocess.Popen(
        [
            sys.executable, "-m", "uvicorn",
            "desk.asgi:create_asgi", "--factory",
            "--host", "127.0.0.1", "--port", str(port),
            "--ws", "websockets-sansio", "--log-level", "error",
        ],
        cwd=str(ROOT),
        env=env,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.PIPE,
        text=True,
    )
    deadline = time.monotonic() + 10.0
    while time.monotonic() < deadline:
        if proc.poll() is not None:
            raise RuntimeError(f"ASGI server exited early: {proc.stderr.read()}")
        try:
            conn = http.client.HTTPConnection("127.0.0.1", port, timeout=1.0)
            conn.request("GET", "/health")
            resp = conn.getresponse()
            resp.read()
            conn.close()
            if resp.status == 200:
                return proc
        except OSError:
            time.sleep(0.05)
    proc.terminate()
    raise RuntimeError("Timed out waiting for isolated ASGI server /health")


def stream_upload(base_url: str, cookie_header: str, task_id: str, attempt_id: str,
                  filename: str, pdf_path: Path, on_mid_stream=None,
                  release_event: threading.Event | None = None,
                  pause_seconds: float = 0.0) -> tuple[int, dict]:
    parsed = urlsplit(base_url)
    size = pdf_path.stat().st_size
    midpoint = max(CHUNK * 2, size // 2)
    attachment = identity()
    path = f"/api/student/homework/{task_id}/files/{attachment}?upload"
    conn = http.client.HTTPConnection(parsed.hostname, parsed.port, timeout=60)
    try:
        conn.putrequest("POST", path)
        conn.putheader("Cookie", cookie_header)
        conn.putheader("X-Desk-File-Name", quote(filename))
        conn.putheader("X-Desk-Attempt", attempt_id)
        conn.putheader("Content-Length", str(size))
        conn.endheaders()
        sent = 0
        paused_at_midpoint = False
        with pdf_path.open("rb") as handle:
            while chunk := handle.read(CHUNK):
                conn.send(chunk)
                sent += len(chunk)
                if not paused_at_midpoint and sent >= midpoint and sent < size:
                    paused_at_midpoint = True
                    if on_mid_stream is not None:
                        on_mid_stream()
                    if release_event is not None:
                        assert release_event.wait(timeout=15.0), "Timed out waiting for overlapping stroke verification"
                if pause_seconds:
                    time.sleep(pause_seconds)
        resp = conn.getresponse()
        raw = resp.read().decode("utf-8", errors="replace")
        body = json.loads(raw) if raw.strip().startswith("{") else {"raw": raw}
        return resp.status, body
    finally:
        conn.close()


def ws_receive(ws, predicate, timeout=10.0):
    deadline = time.monotonic() + timeout
    while True:
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise TimeoutError("Timed out waiting for matching WebSocket frame")
        frame = json.loads(ws.recv(timeout=remaining))
        if predicate(frame):
            return frame


def run_benchmark(uploads: int = 4, size_mib: int = 8, strokes: int = 20) -> dict:
    if uploads < 2:
        raise ValueError("Benchmark requires at least 2 concurrent uploads")
    if strokes < 1:
        raise ValueError("Benchmark requires at least 1 live stroke")
    with tempfile.TemporaryDirectory(prefix="desk-ram-bench-") as tmp:
        tmp_dir = Path(tmp)
        db_path = tmp_dir / "bench.sqlite3"
        pdf_path = tmp_dir / "payload.pdf"
        actual_bytes = build_valid_pdf(pdf_path, size_mib * 1024 * 1024)
        port = find_free_port()
        base = f"http://127.0.0.1:{port}"
        proc = start_isolated_server(db_path, port, max_docs=uploads, max_file_bytes=actual_bytes + CHUNK)
        try:
            teacher = Client(base)
            teacher.call("/api/login", {"password": PASSWORD})
            board_id = teacher.call("/api/boards", {"title": "Benchmark Board"})["id"]
            board_path = f"/api/boards/{board_id}"
            student_id = teacher.call("/api/students", {"name": "Bench Student", "username": "bench"})["id"]
            token = teacher.call(f"/api/students/{student_id}/enrollment", {})["token"]
            student = Client(base, role="student")
            student.call("/api/student/register", {"password": PASSWORD, "token": token})
            teacher.call(f"{board_path}/assignment", {"student": student_id})
            task_id = teacher.call(
                f"{board_path}/homework",
                {"student": student_id, "text": "Benchmark upload", "due": int(time.time()) + 7200},
            )["id"]
            invite = teacher.call(f"{board_path}/sync")["invite"]
            teacher.call(f"{board_path}/leave", {
                "role": "teacher", "client": teacher.actor, "connection": teacher.connection,
            })

            teacher_cookie = "; ".join(f"{c.name}={c.value}" for c in teacher.cookies)
            student_cookie = "; ".join(f"{c.name}={c.value}" for c in student.cookies)
            ws_url = base.replace("http://", "ws://", 1) + f"{board_path}/ws"

            with connect(ws_url, origin=base, additional_headers={"Cookie": teacher_cookie}) as ws_teacher, \
                 connect(ws_url, origin=base) as ws_guest:
                ws_teacher.send(json.dumps({"type": "hello", "client": teacher.actor, "role": "teacher"}))
                ws_guest.send(json.dumps({"type": "hello", "client": str(uuid.uuid4()), "role": "guest", "invite": invite}))
                ws_receive(ws_teacher, lambda f: f.get("type") == "state" and f["state"]["participants"] == 2)
                ws_receive(ws_guest, lambda f: f.get("type") == "state" and f["state"]["participants"] == 2)

                # Capture steady baseline RSS before starting concurrent workload.
                baseline_samples = []
                for _ in range(5):
                    rss = sample_rss_kib(proc.pid)
                    if rss is not None:
                        baseline_samples.append(rss)
                    time.sleep(0.03)
                baseline_kib = max(baseline_samples)

                peak_kib = baseline_kib
                stop_sampler = threading.Event()

                def sampler():
                    nonlocal peak_kib
                    while not stop_sampler.is_set():
                        rss = sample_rss_kib(proc.pid)
                        if rss is not None and rss > peak_kib:
                            peak_kib = rss
                        stop_sampler.wait(0.02)

                sampler_thread = threading.Thread(target=sampler, daemon=True)
                sampler_thread.start()

                stream_lock = threading.Lock()
                in_flight = 0
                all_streaming = threading.Event()
                overlap_verified = threading.Event()
                overlapped_strokes = 0

                def mark_mid_stream():
                    nonlocal in_flight
                    with stream_lock:
                        in_flight += 1
                        if in_flight == uploads:
                            all_streaming.set()

                attempt_id = identity()
                # Open the draft once so concurrent uploads target the same active draft cleanly.
                init_pdf = tmp_dir / "init.pdf"
                build_valid_pdf(init_pdf, 2048)
                init_status, _ = stream_upload(
                    base, student_cookie, task_id, attempt_id, "init.pdf", init_pdf,
                )
                assert init_status == 201, init_status

                t0 = time.monotonic()
                drawn_ids = []
                received_ids = set()
                draw_error = []

                def draw_live_strokes():
                    nonlocal overlapped_strokes
                    try:
                        assert all_streaming.wait(timeout=15.0), "Concurrent uploads did not reach mid-stream together"
                        for idx in range(strokes):
                            op = put({**stroke(), "points": [[10 + idx * 5, 20], [30 + idx * 5, 50 + idx]]})
                            obj_id = op["object"]
                            drawn_ids.append(obj_id)
                            ws_teacher.send(json.dumps({
                                "type": "preview",
                                "data": {"id": obj_id, "item": {**op["value"], "points": [op["value"]["points"][0]]}},
                            }))
                            reply_id = identity()
                            ws_teacher.send(json.dumps({
                                "type": "operation", "reply": reply_id, "client": teacher.actor, "data": op,
                            }))
                            ack = ws_receive(ws_teacher, lambda f, r=reply_id: f.get("type") == "ack" and f.get("reply") == r)
                            assert ack["result"]["status"] == "applied", ack
                            while obj_id not in received_ids:
                                frame = ws_receive(ws_guest, lambda f: f.get("type") == "state")
                                for ev in frame["state"].get("events", []):
                                    change = ev.get("change")
                                    if change:
                                        received_ids.add(change["id"])
                                for obj in frame["state"].get("objects", []):
                                    received_ids.add(obj["id"])
                            if not overlap_verified.is_set():
                                with stream_lock:
                                    assert in_flight == uploads, f"Expected {uploads} mid-stream uploads, got {in_flight}"
                                overlapped_strokes += 1
                                overlap_verified.set()
                    except BaseException as exc:
                        overlap_verified.set()
                        draw_error.append(exc)

                draw_thread = threading.Thread(target=draw_live_strokes, daemon=True)
                draw_thread.start()

                with ThreadPoolExecutor(max_workers=uploads) as pool:
                    futures = [
                        pool.submit(
                            stream_upload, base, student_cookie, task_id, attempt_id,
                            f"stream-{i + 1}.pdf", pdf_path, mark_mid_stream, overlap_verified, 0.001,
                        )
                        for i in range(uploads)
                    ]
                    upload_results = [future.result() for future in futures]

                draw_thread.join(timeout=15.0)
                elapsed = time.monotonic() - t0
                stop_sampler.set()
                sampler_thread.join(timeout=2.0)

                if draw_error:
                    raise draw_error[0]
                assert all_streaming.is_set() and overlap_verified.is_set() and overlapped_strokes >= 1
                for status_code, body in upload_results:
                    assert status_code == 201, (status_code, body)
                    assert body["size"] == actual_bytes, (body["size"], actual_bytes)
                assert len(drawn_ids) == strokes and set(drawn_ids) <= received_ids

            snapshot = teacher.call(f"{board_path}/sync")
            snapshot_ids = {item["id"] for item in snapshot["objects"]}
            assert set(drawn_ids) <= snapshot_ids
            meta = student.call(f"/api/student/homework/{task_id}/files")
            draft_files = meta["attempts"][0]["files"]
            assert len(draft_files) == uploads + 1

            baseline_mib = round(baseline_kib / 1024, 2)
            peak_mib = round(peak_kib / 1024, 2)
            delta_mib = round((peak_kib - baseline_kib) / 1024, 2)
            return {
                "workload": {
                    "concurrent_uploads": uploads,
                    "upload_size_bytes": actual_bytes,
                    "upload_size_mib": round(actual_bytes / (1024 * 1024), 2),
                    "live_strokes": strokes,
                },
                "baseline_rss_mib": baseline_mib,
                "peak_rss_mib": peak_mib,
                "delta_rss_mib": delta_mib,
                "elapsed_seconds": round(elapsed, 2),
            }
        finally:
            proc.terminate()
            try:
                proc.wait(timeout=5)
            except subprocess.TimeoutExpired:
                proc.kill()
                proc.wait(timeout=2)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--uploads", type=int, default=4, help="Concurrent streaming uploads")
    parser.add_argument("--size-mib", type=int, default=8, help="Size of each uploaded PDF in MiB")
    parser.add_argument("--strokes", type=int, default=20, help="Overlapping live board WebSocket strokes")
    parser.add_argument("--json", action="store_true", help="Output JSON summary")
    args = parser.parse_args()

    result = run_benchmark(uploads=args.uploads, size_mib=args.size_mib, strokes=args.strokes)
    if args.json:
        print(json.dumps(result, indent=2))
    else:
        w = result["workload"]
        print(
            f"Workload: {w['concurrent_uploads']} concurrent x {w['upload_size_mib']:.2f} MiB streaming uploads "
            f"+ {w['live_strokes']} verified live board strokes ({result['elapsed_seconds']:.2f}s)"
        )
        print(
            f"Server RSS: baseline {result['baseline_rss_mib']:.2f} MiB, "
            f"peak {result['peak_rss_mib']:.2f} MiB, delta +{result['delta_rss_mib']:.2f} MiB"
        )


if __name__ == "__main__":
    main()
