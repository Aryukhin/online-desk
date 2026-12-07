import argparse
import getpass
import os
import sqlite3
import tempfile
import time
from pathlib import Path

from .messaging import Messengers, poll_telegram
from .sms import SmsError, SmsRu, send_reminders
from .store import Store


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
    reminders = commands.add_parser("reminders", help="Отправить напоминания о ближайших сроках сдачи")
    reminders.add_argument("--loop", action="store_true")
    args = parser.parse_args()
    path = os.environ.get("DESK_DB", "data/desk.sqlite3")
    if args.command == "backup":
        print(backup(path, args.target))
    elif args.command == "reminders":
        provider = SmsRu.configured()
        messengers = Messengers.configured()
        if provider is None and not (messengers.telegram or messengers.whatsapp):
            parser.error("Настройте хотя бы один канал напоминаний.")
        store = Store(path)
        try:
            while True:
                if messengers.telegram:
                    try:
                        poll_telegram(store, messengers.telegram)
                    except SmsError:
                        print("Telegram временно недоступен.", flush=True)
                count = send_reminders(store, provider, messengers=messengers)
                if count or not args.loop:
                    print(f"Принято напоминаний — {count}", flush=True)
                if not args.loop:
                    break
                time.sleep(5 if messengers.telegram else 60)
        except KeyboardInterrupt:
            pass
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
        import uvicorn

        from .asgi import MAX_FRAME

        uvicorn.run(
            "desk.asgi:create_asgi", factory=True, host=host, port=port, workers=1,
            ws="websockets-sansio", ws_max_size=MAX_FRAME, ws_ping_interval=4,
            ws_ping_timeout=8, timeout_graceful_shutdown=5,
        )


if __name__ == "__main__":
    main()
