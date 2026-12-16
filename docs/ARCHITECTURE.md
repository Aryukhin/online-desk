# Online Desk map

Online Desk is a shared teaching board with teacher and student accounts, guest links and homework. The Russian README covers local setup, operations and browser checks.

| Area | Start here | Check |
| --- | --- | --- |
| HTTP and board operations | `desk/web.py`, `desk/protocol.py` | `tests/test_desk.py` |
| Real-time updates | `desk/asgi.py`, `desk/static/socket.js` | `tests/test_socket.py` |
| Canvas, offline state and caching | `desk/static/app.js`, `canvas.js`, `storage.js`, `sw.js` | `tests/browser.py` |
| SQLite and migrations | `desk/store.py`, `desk/schema.py` | Desk and school unit suites |
| Accounts and homework | `desk/school.py`, `desk/cabinet.py`, `desk/homework_files.py`, `desk/static/school.js` | `tests/test_school.py`, `tests/browser_school.py` |

The ASGI entry point handles WebSockets and adapts the HTTP application. Check both paths when changing access rules or synchronization. Preserve replay behavior after reconnects, role boundaries and private teacher notes. Use temporary databases and test senders.

Update this map when boundaries move. Record durable design decisions with their reasons here. Keep feature goals and acceptance criteria in the corresponding feature thread until changes land.
