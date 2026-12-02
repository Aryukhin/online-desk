import argparse
import getpass
import os
import sqlite3
import tempfile
from pathlib import Path
from socketserver import ThreadingMixIn
from wsgiref.simple_server import WSGIServer, make_server

from .store import Store
from .web import create_app


class LocalServer(ThreadingMixIn, WSGIServer):
    daemon_threads = True


def backup(source, target):
    source, target = Path(source).resolve(), Path(target).resolve()
    if not source.is_file() or source == target:
        raise ValueError("Укажите существующую базу и отдельный путь для копии.")
    target.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    descriptor, temporary = tempfile.mkstemp(dir=target.parent, prefix=".desk-backup-")
    os.close(descriptor)
    try:
        src = sqlite3.connect(source.as_uri() + "?mode=ro", uri=True)
        dst = sqlite3.connect(temporary)
        try:
            src.backup(dst)
            if dst.execute("PRAGMA integrity_check").fetchone()[0] != "ok":
                raise ValueError("SQLite обнаружил ошибки в копии.")
        finally:
            src.close()
            dst.close()
        os.replace(temporary, target)
    finally:
        Path(temporary).unlink(missing_ok=True)
    return target


def main():
    parser = argparse.ArgumentParser(description="Сервер доски для занятий")
    commands = parser.add_subparsers(dest="command")
    serve = commands.add_parser("serve")
    serve.add_argument("--host", default="127.0.0.1")
    serve.add_argument("--port", type=int, default=8000)
    save = commands.add_parser("backup")
    save.add_argument("target")
    commands.add_parser("password")
    args = parser.parse_args()
    path = os.environ.get("DESK_DB", "data/desk.sqlite3")
    if args.command == "backup":
        print(backup(path, args.target))
    elif args.command == "password":
        password = getpass.getpass("Новый пароль: ")
        if password != getpass.getpass("Повторите пароль: "):
            parser.error("Пароли не совпадают.")
        try:
            store = Store(path, password)
            with store.connect() as db:
                store.set_password(db, password)
        except ValueError as error:
            parser.error(str(error))
        (Path(path).parent / "teacher-password.txt").unlink(missing_ok=True)
        print("Пароль изменён, прежние сеансы завершены.")
    else:
        host = getattr(args, "host", "127.0.0.1")
        port = getattr(args, "port", 8000)
        with make_server(host, port, create_app(), server_class=LocalServer) as server:
            print(f"Доска доступна на http://{host}:{port}", flush=True)
            try:
                server.serve_forever()
            except KeyboardInterrupt:
                pass


if __name__ == "__main__":
    main()
