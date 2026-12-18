import hashlib
import hmac
import json
import os
import secrets
import sqlite3
import time
import uuid
from contextlib import contextmanager
from pathlib import Path

from .assets import migrate_images
from .schema import DATABASE_VERSION, MIGRATIONS, SCHOOL_SCHEMA

PASSWORD_MIN_LENGTH = 8
SESSION_AGE = 30 * 86400
DEFAULT_LINK_ID = "default"


SCHEMA = """
CREATE TABLE IF NOT EXISTS settings (key TEXT PRIMARY KEY, value TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS sessions (token TEXT PRIMARY KEY, expires INTEGER NOT NULL);
CREATE TABLE IF NOT EXISTS boards (
    id TEXT PRIMARY KEY,
    title TEXT NOT NULL,
    invite TEXT NOT NULL,
    updated INTEGER NOT NULL
);
CREATE TABLE IF NOT EXISTS objects (
    board TEXT NOT NULL REFERENCES boards(id),
    id TEXT NOT NULL,
    revision TEXT NOT NULL,
    source TEXT,
    position INTEGER NOT NULL,
    value TEXT,
    PRIMARY KEY (board, id)
);
CREATE TABLE IF NOT EXISTS operations (
    seq INTEGER PRIMARY KEY,
    board TEXT NOT NULL REFERENCES boards(id),
    id TEXT NOT NULL,
    actor TEXT NOT NULL,
    kind TEXT NOT NULL,
    status TEXT NOT NULL,
    target TEXT,
    before TEXT,
    after TEXT,
    undone INTEGER NOT NULL DEFAULT 0,
    UNIQUE (board, id)
);
CREATE INDEX IF NOT EXISTS operations_board ON operations(board, seq);
CREATE INDEX IF NOT EXISTS operations_actor ON operations(board, actor, seq);
PRAGMA user_version=1;
"""


def digest(token):
    return hashlib.sha256(token.encode()).hexdigest()


def password_hash(password, salt):
    return hashlib.scrypt(password.encode(), salt=bytes.fromhex(salt), n=16384, r=8, p=1).hex()


def password_record(password):
    salt = secrets.token_hex(16)
    return salt + ":" + password_hash(password, salt)


def check_password(password, record):
    salt, expected = record.split(":")
    return hmac.compare_digest(password_hash(password, salt), expected)


def encode(value):
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"), allow_nan=False)


class Store:
    def __init__(self, path, password=None):
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        with self.connect() as db:
            db.execute("PRAGMA journal_mode=WAL")
            db.execute("BEGIN IMMEDIATE")
            version = db.execute("PRAGMA user_version").fetchone()[0]
            if not 0 <= version <= DATABASE_VERSION:
                raise RuntimeError("Эта версия приложения не поддерживает формат базы.")
            migrations = {1: SCHEMA, 2: SCHOOL_SCHEMA, **MIGRATIONS}
            for target in range(version + 1, DATABASE_VERSION + 1):
                for statement in migrations[target].split(";"):
                    if statement.strip():
                        db.execute(statement)
                if target == 3:
                    migrate_images(db)
                db.execute(f"PRAGMA user_version={target}")
            if db.execute("SELECT 1 FROM settings WHERE key='password'").fetchone():
                return
            if password is None:
                password_file = self.path.parent / "teacher-password.txt"
                if password_file.exists():
                    password = password_file.read_text().strip()
                else:
                    password = secrets.token_urlsafe(24)
                    with os.fdopen(os.open(password_file, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600), "w") as file:
                        file.write(password + "\n")
                    print(f"Пароль преподавателя записан в {password_file.resolve()}", flush=True)
            self.set_password(db, password)

    @contextmanager
    def connect(self):
        db = sqlite3.connect(self.path, timeout=10)
        db.row_factory = sqlite3.Row
        db.execute("PRAGMA foreign_keys=ON")
        try:
            with db:
                yield db
        finally:
            db.close()

    def set_password(self, db, password):
        if not PASSWORD_MIN_LENGTH <= len(password) <= 256:
            raise ValueError(f"Пароль должен содержать от {PASSWORD_MIN_LENGTH} до 256 символов.")
        db.execute("INSERT OR REPLACE INTO settings VALUES ('password', ?)", (password_record(password),))
        db.execute("DELETE FROM sessions")

    def login(self, db, password):
        record = db.execute("SELECT value FROM settings WHERE key='password'").fetchone()[0]
        if not check_password(password, record):
            return None
        token = secrets.token_urlsafe(32)
        now = int(time.time())
        db.execute("DELETE FROM sessions WHERE expires <= ?", (now,))
        db.execute("INSERT INTO sessions VALUES (?, ?)", (digest(token), now + SESSION_AGE))
        return token

    def snapshot(self, db, board):
        rows = db.execute("SELECT * FROM objects WHERE board=? AND value IS NOT NULL ORDER BY position,rowid", (board,))
        return [self.object_record(row) for row in rows]

    @staticmethod
    def board_root(db, board):
        row = db.execute("SELECT board FROM lessons WHERE id=?", (board,)).fetchone()
        return row["board"] if row else board

    @staticmethod
    def board_family(db, root):
        return [root, *[row["id"] for row in db.execute(
            "SELECT id FROM lessons WHERE board=? AND id!=?", (root, root),
        )]]

    def delete_board(self, db, board):
        for target in reversed(self.board_family(db, board)):
            db.execute("DELETE FROM operations WHERE board=?", (target,))
            db.execute("DELETE FROM objects WHERE board=?", (target,))
            db.execute("DELETE FROM settings WHERE key IN (?, ?)", ("view:" + target, "grid:" + target))
            db.execute("DELETE FROM boards WHERE id=?", (target,))

    @staticmethod
    def _guest_link_record(row):
        lesson = row["lesson"]
        return {
            "id": row["id"],
            "scope": "lesson" if lesson is not None else "board",
            "lesson": lesson,
            "mode": row["mode"],
            "token": row["token"],
        }

    def list_guest_links(self, db, root):
        root_row = db.execute("SELECT invite FROM boards WHERE id=?", (root,)).fetchone()
        if root_row is None:
            return []
        links = [{
            "id": DEFAULT_LINK_ID, "scope": "board", "lesson": None, "mode": "edit", "token": root_row["invite"],
        }]
        rows = db.execute(
            "SELECT id,lesson,mode,token FROM guest_links WHERE board=? ORDER BY created DESC,id",
            (root,),
        ).fetchall()
        links.extend(self._guest_link_record(row) for row in rows)
        return links

    @staticmethod
    def count_guest_links(db, root):
        if not db.execute("SELECT 1 FROM boards WHERE id=?", (root,)).fetchone():
            return 0
        extra = db.execute("SELECT count(*) FROM guest_links WHERE board=?", (root,)).fetchone()[0]
        return 1 + extra

    def lookup_guest_link(self, db, token):
        row = db.execute("SELECT id,board,lesson,mode,token FROM guest_links WHERE token=?", (token,)).fetchone()
        if row:
            return {**self._guest_link_record(row), "board": row["board"]}
        root = db.execute("""
            SELECT b.id FROM boards b WHERE b.invite=? AND NOT EXISTS (
                SELECT 1 FROM lessons l WHERE l.id=b.id AND l.board!=b.id
            )
        """, (token,)).fetchone()
        if root:
            return {
                "id": DEFAULT_LINK_ID, "scope": "board", "lesson": None, "mode": "edit",
                "token": token, "board": root["id"],
            }
        return None

    def create_guest_link(self, db, root, scope, lesson, mode):
        if scope not in ("board", "lesson") or mode not in ("edit", "view"):
            raise ValueError("Некорректные параметры ссылки.")
        if scope == "board":
            if lesson is not None:
                raise ValueError("Для ссылки на всю доску занятие не указывается.")
        else:
            if not lesson or not db.execute(
                "SELECT 1 FROM lessons WHERE id=? AND board=? AND id!=?",
                (lesson, root, root),
            ).fetchone():
                raise ValueError("Выберите занятие этой доски.")
        link_id = str(uuid.uuid4())
        token = secrets.token_urlsafe(32)
        db.execute(
            "INSERT INTO guest_links (id,board,lesson,mode,token,created) VALUES (?,?,?,?,?,?)",
            (link_id, root, lesson, mode, token, int(time.time() * 1000)),
        )
        return {"id": link_id, "scope": scope, "lesson": lesson, "mode": mode, "token": token}

    def rotate_guest_link(self, db, root, link_id=DEFAULT_LINK_ID):
        if link_id == DEFAULT_LINK_ID:
            row = db.execute("SELECT invite FROM boards WHERE id=?", (root,)).fetchone()
            if row is None:
                return None, []
            token = secrets.token_urlsafe(32)
            db.execute("UPDATE boards SET invite=? WHERE id=?", (token, root))
            return {"id": DEFAULT_LINK_ID, "scope": "board", "lesson": None, "mode": "edit", "token": token}, [digest(row["invite"])]
        row = db.execute("SELECT id,lesson,mode,token FROM guest_links WHERE board=? AND id=?", (root, link_id)).fetchone()
        if row is None:
            return None, []
        token = secrets.token_urlsafe(32)
        db.execute("UPDATE guest_links SET token=? WHERE board=? AND id=?", (token, root, link_id))
        updated = {**self._guest_link_record(row), "token": token}
        return updated, [digest(row["token"])]

    def revoke_guest_link(self, db, root, link_id):
        if link_id == DEFAULT_LINK_ID:
            return self.rotate_guest_link(db, root, DEFAULT_LINK_ID)
        row = db.execute("DELETE FROM guest_links WHERE board=? AND id=? RETURNING token", (root, link_id)).fetchone()
        if row is None:
            return None, []
        return None, [digest(row["token"])]

    def revoke_all_guest_links(self, db, root):
        row = db.execute("SELECT invite FROM boards WHERE id=?", (root,)).fetchone()
        if row is None:
            return None, []
        extras = db.execute("DELETE FROM guest_links WHERE board=? RETURNING token", (root,)).fetchall()
        token = secrets.token_urlsafe(32)
        db.execute("UPDATE boards SET invite=? WHERE id=?", (token, root))
        return token, [digest(row["invite"]), *(digest(item["token"]) for item in extras)]

    def get_view(self, db, board):
        row = db.execute("SELECT value FROM settings WHERE key=?", ("view:" + board,)).fetchone()
        return json.loads(row["value"]) if row else None

    def set_view(self, db, board, view):
        db.execute("INSERT OR REPLACE INTO settings VALUES (?, ?)", ("view:" + board, encode(view)))

    def get_grid(self, db, board):
        row = db.execute("SELECT value FROM settings WHERE key=?", ("grid:" + board,)).fetchone()
        return row["value"] if row else "dots"

    def set_grid(self, db, board, mode):
        db.execute("INSERT OR REPLACE INTO settings VALUES (?, ?)", ("grid:" + board, mode))

    @staticmethod
    def object_record(row):
        return {
            "id": row["id"], "revision": row["revision"], "source": row["source"],
            "position": row["position"], "value": json.loads(row["value"]) if row["value"] is not None else None,
        }

    def apply(self, db, board, actor, op):
        previous = db.execute("SELECT * FROM operations WHERE board=? AND id=?", (board, op["id"])).fetchone()
        if previous:
            if previous["actor"] != actor:
                return {"id": op["id"], "status": "conflict"}
            return self.result(previous)

        kind = op["kind"]
        if kind == "batch":
            return self._apply_batch(db, board, actor, op)
        if kind == "undo":
            return self._apply_undo(db, board, actor, op)
        if kind == "redo":
            return self._apply_redo(db, board, actor, op)

        status = "applied"
        before = None
        after = None
        object_id = op.get("object")
        row = db.execute("SELECT * FROM objects WHERE board=? AND id=?", (board, object_id)).fetchone()
        if row:
            before = self.object_record(row)
        seq = db.execute(
            "INSERT INTO operations (board,id,actor,kind,status,target) VALUES (?,?,?,?,?,?) RETURNING seq",
            (board, op["id"], actor, kind, status, object_id),
        ).fetchone()[0]
        revision = before["revision"] if before else None
        if revision != op["expected"] or (before is not None and before["value"] is None):
            status = "conflict"
        elif kind == "delete" and before is None:
            status = "conflict"
        else:
            after = {
                "id": object_id, "revision": op["id"], "source": op["id"],
                "position": before["position"] if before else seq, "value": op.get("value"),
            }
        if after is not None:
            self._write_object(db, board, after)
            self._clear_redo(db, board, actor)
            db.execute("UPDATE boards SET updated=? WHERE id=?", (int(time.time() * 1000), board))
        db.execute(
            "UPDATE operations SET status=?, before=?, after=? WHERE seq=?",
            (status, encode(before) if after is not None and before is not None else None,
             encode(after) if after is not None else None, seq),
        )
        return {"id": op["id"], "seq": seq, "status": status, "change": after}

    @staticmethod
    def _write_object(db, board, record):
        db.execute(
            """INSERT INTO objects VALUES (?, ?, ?, ?, ?, ?)
               ON CONFLICT(board,id) DO UPDATE SET revision=excluded.revision,
               source=excluded.source, value=excluded.value""",
            (board, record["id"], record["revision"], record["source"], record["position"],
             encode(record["value"]) if record["value"] is not None else None),
        )

    @staticmethod
    def _clear_redo(db, board, actor):
        db.execute(
            "UPDATE operations SET undone=1 WHERE board=? AND actor=? AND kind='undo' AND status='applied' AND undone=0",
            (board, actor),
        )

    def _apply_batch(self, db, board, actor, op):
        items = op["ops"]
        status = "applied"
        befores = []
        afters = []
        seq = db.execute(
            "INSERT INTO operations (board,id,actor,kind,status,target) VALUES (?,?,?,?,?,?) RETURNING seq",
            (board, op["id"], actor, "batch", status, None),
        ).fetchone()[0]
        seen = set()
        for sub in items:
            object_id = sub["object"]
            if object_id in seen:
                status = "conflict"
                break
            seen.add(object_id)
            row = db.execute("SELECT * FROM objects WHERE board=? AND id=?", (board, object_id)).fetchone()
            before = self.object_record(row) if row else None
            revision = before["revision"] if before else None
            if revision != sub["expected"] or (before is not None and before["value"] is None):
                status = "conflict"
                break
            if sub["kind"] == "delete" and before is None:
                status = "conflict"
                break
            befores.append(before)
            afters.append({
                "id": object_id, "revision": op["id"], "source": op["id"],
                "position": before["position"] if before else seq, "value": sub.get("value"),
            })
        if status == "applied" and afters:
            for record in afters:
                self._write_object(db, board, record)
            self._clear_redo(db, board, actor)
            db.execute("UPDATE boards SET updated=? WHERE id=?", (int(time.time() * 1000), board))
            db.execute(
                "UPDATE operations SET status=?, before=?, after=? WHERE seq=?",
                (status, encode(befores), encode(afters), seq),
            )
            return {"id": op["id"], "seq": seq, "status": status, "changes": afters}
        status = "empty" if not items else "conflict"
        db.execute("UPDATE operations SET status=? WHERE seq=?", (status, seq))
        return {"id": op["id"], "seq": seq, "status": status, "change": None}

    def _apply_undo(self, db, board, actor, op):
        candidates = db.execute(
            """SELECT * FROM operations WHERE board=? AND actor=? AND kind NOT IN ('undo', 'redo')
               AND status='applied' AND undone=0 ORDER BY seq DESC LIMIT 50""", (board, actor),
        ).fetchall()
        chosen = None
        chosen_befores = None
        chosen_afters = None
        had_conflict = False
        for cand in candidates:
            if cand["kind"] == "batch":
                orig_befores = json.loads(cand["before"]) if cand["before"] else []
                orig_afters = json.loads(cand["after"]) if cand["after"] else []
                cur_befores = []
                cur_afters = []
                ok = bool(orig_afters)
                for ob, oa in zip(orig_befores, orig_afters):
                    row = db.execute("SELECT * FROM objects WHERE board=? AND id=?", (board, oa["id"])).fetchone()
                    cur = self.object_record(row) if row else None
                    if cur is None or cur["source"] != cand["id"]:
                        ok = False
                        break
                    cur_befores.append(cur)
                    cur_afters.append({
                        "id": oa["id"], "revision": op["id"], "source": ob["source"] if ob else None,
                        "position": cur["position"], "value": ob["value"] if ob else None,
                    })
                if ok:
                    chosen, chosen_befores, chosen_afters = cand, cur_befores, cur_afters
                    break
                had_conflict = True
            else:
                object_id = cand["target"]
                row = db.execute("SELECT * FROM objects WHERE board=? AND id=?", (board, object_id)).fetchone()
                cur = self.object_record(row) if row else None
                if cur is None or cur["source"] != cand["id"]:
                    had_conflict = True
                    continue
                original = json.loads(cand["before"]) if cand["before"] else None
                chosen = cand
                chosen_befores = cur
                chosen_afters = {
                    "id": object_id, "revision": op["id"], "source": original["source"] if original else None,
                    "position": cur["position"], "value": original["value"] if original else None,
                }
                break

        status = "applied" if chosen else ("conflict" if had_conflict else "empty")
        target_id = chosen["target"] if chosen else (candidates[0]["target"] if candidates else None)
        seq = db.execute(
            "INSERT INTO operations (board,id,actor,kind,status,target) VALUES (?,?,?,?,?,?) RETURNING seq",
            (board, op["id"], actor, "undo", status, target_id),
        ).fetchone()[0]
        if not chosen:
            return {"id": op["id"], "seq": seq, "status": status, "change": None}

        is_batch = isinstance(chosen_afters, list)
        for record in (chosen_afters if is_batch else [chosen_afters]):
            self._write_object(db, board, record)
        db.execute("UPDATE operations SET undone=1 WHERE seq=?", (chosen["seq"],))
        db.execute("UPDATE boards SET updated=? WHERE id=?", (int(time.time() * 1000), board))
        db.execute(
            "UPDATE operations SET status=?, before=?, after=? WHERE seq=?",
            (status, encode(chosen_befores), encode(chosen_afters), seq),
        )
        res = {"id": op["id"], "seq": seq, "status": status}
        if is_batch:
            res["changes"] = chosen_afters
        else:
            res["change"] = chosen_afters
        if had_conflict:
            res["skipped"] = True
        return res

    @staticmethod
    def _can_redo_object(db, board, actor, cand, expected_after, cur):
        if cur is None:
            return False
        if cur["revision"] == cand["id"]:
            return True
        if cur["source"] != expected_after["source"] or cur["value"] != expected_after["value"]:
            return False
        return db.execute(
            """SELECT 1 FROM operations WHERE board=? AND id=? AND actor=?
               AND kind='redo' AND status='applied' AND seq>?""",
            (board, cur["revision"], actor, cand["seq"]),
        ).fetchone() is not None

    def _apply_redo(self, db, board, actor, op):
        candidates = db.execute(
            """SELECT * FROM operations WHERE board=? AND actor=? AND kind='undo'
               AND status='applied' AND undone=0 ORDER BY seq DESC LIMIT 50""", (board, actor),
        ).fetchall()
        chosen = None
        chosen_befores = None
        chosen_afters = None
        orig_op_id = None
        had_conflict = False
        for cand in candidates:
            undo_before = json.loads(cand["before"]) if cand["before"] else None
            undo_after = json.loads(cand["after"]) if cand["after"] else None
            if not undo_before or not undo_after:
                continue
            if isinstance(undo_after, list):
                cur_befores = []
                cur_afters = []
                ok = True
                for ub, ua in zip(undo_before, undo_after):
                    row = db.execute("SELECT * FROM objects WHERE board=? AND id=?", (board, ua["id"])).fetchone()
                    cur = self.object_record(row) if row else None
                    if not self._can_redo_object(db, board, actor, cand, ua, cur):
                        ok = False
                        break
                    cur_befores.append(cur)
                    cur_afters.append({
                        "id": ua["id"], "revision": op["id"], "source": ub["source"],
                        "position": cur["position"], "value": ub["value"],
                    })
                if ok:
                    chosen, chosen_befores, chosen_afters = cand, cur_befores, cur_afters
                    orig_op_id = undo_before[0]["source"]
                    break
                had_conflict = True
            else:
                object_id = undo_after["id"]
                row = db.execute("SELECT * FROM objects WHERE board=? AND id=?", (board, object_id)).fetchone()
                cur = self.object_record(row) if row else None
                if not self._can_redo_object(db, board, actor, cand, undo_after, cur):
                    had_conflict = True
                    continue
                chosen = cand
                chosen_befores = cur
                chosen_afters = {
                    "id": object_id, "revision": op["id"], "source": undo_before["source"],
                    "position": cur["position"], "value": undo_before["value"],
                }
                orig_op_id = undo_before["source"]
                break

        status = "applied" if chosen else ("conflict" if had_conflict else "empty")
        target_id = chosen["target"] if chosen else None
        seq = db.execute(
            "INSERT INTO operations (board,id,actor,kind,status,target) VALUES (?,?,?,?,?,?) RETURNING seq",
            (board, op["id"], actor, "redo", status, target_id),
        ).fetchone()[0]
        if not chosen:
            return {"id": op["id"], "seq": seq, "status": status, "change": None}

        is_batch = isinstance(chosen_afters, list)
        for record in (chosen_afters if is_batch else [chosen_afters]):
            self._write_object(db, board, record)
        db.execute("UPDATE operations SET undone=1 WHERE seq=?", (chosen["seq"],))
        if orig_op_id:
            db.execute("UPDATE operations SET undone=0 WHERE board=? AND id=?", (board, orig_op_id))
        db.execute("UPDATE boards SET updated=? WHERE id=?", (int(time.time() * 1000), board))
        db.execute(
            "UPDATE operations SET status=?, before=?, after=? WHERE seq=?",
            (status, encode(chosen_befores), encode(chosen_afters), seq),
        )
        res = {"id": op["id"], "seq": seq, "status": status}
        if is_batch:
            res["changes"] = chosen_afters
        else:
            res["change"] = chosen_afters
        return res

    @staticmethod
    def result(row):
        after = json.loads(row["after"]) if row["after"] else None
        if isinstance(after, list):
            return {"id": row["id"], "seq": row["seq"], "status": row["status"], "changes": after}
        return {"id": row["id"], "seq": row["seq"], "status": row["status"], "change": after}
