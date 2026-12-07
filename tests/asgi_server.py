import socket
import threading
import time
from contextlib import contextmanager

import uvicorn

from desk.asgi import MAX_FRAME, DeskASGI
from desk.store import Store
from desk.web import App


@contextmanager
def serve(path, password, send_sms=None):
    with socket.socket() as listener:
        listener.bind(("127.0.0.1", 0))
        port = listener.getsockname()[1]
        application = DeskASGI(App(Store(path, password), send_sms=send_sms))
        server = uvicorn.Server(uvicorn.Config(
            application, ws="websockets-sansio", ws_max_size=MAX_FRAME, ws_ping_interval=4,
            ws_ping_timeout=8, log_level="error", timeout_graceful_shutdown=3,
        ))
        thread = threading.Thread(target=server.run, kwargs={"sockets": [listener]}, daemon=True)
        thread.start()
        try:
            deadline = time.monotonic() + 5
            while not server.started and thread.is_alive() and time.monotonic() < deadline:
                time.sleep(0.01)
            if not server.started:
                raise RuntimeError("ASGI test server did not start")
            yield f"http://127.0.0.1:{port}"
        finally:
            server.should_exit = True
            thread.join(timeout=5)
