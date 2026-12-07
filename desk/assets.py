import base64
import hashlib
import json
import re

from .protocol import require

ASSET_ID = re.compile(r"[a-f0-9]{64}")
IMAGE_SRC = re.compile(r"data:(image/(?:png|jpeg|webp));base64,([A-Za-z0-9+/=]+)")
MAX_IMAGE_BYTES = 900_000


def valid_image(mime, data):
    if mime == "image/png":
        return data.startswith(b"\x89PNG\r\n\x1a\n")
    if mime == "image/jpeg":
        return data.startswith(b"\xff\xd8\xff")
    if mime == "image/webp":
        return data.startswith(b"RIFF") and data[8:12] == b"WEBP"
    return False


def save_image(db, board, mime, data):
    require(0 < len(data) <= MAX_IMAGE_BYTES, "Изображение превышает допустимый размер.")
    require(valid_image(mime, data), "Ожидается изображение PNG, JPEG или WebP.")
    asset = hashlib.sha256(data).hexdigest()
    db.execute("INSERT OR IGNORE INTO board_assets VALUES (?,?,?,?)", (board, asset, mime, data))
    return asset


def canonical_image(db, board, value):
    if value.get("type") != "image":
        return value
    if "src" in value:
        match = IMAGE_SRC.fullmatch(value["src"])
        require(match is not None, "Изображение не удалось прочитать.")
        try:
            data = base64.b64decode(match[2], validate=True)
        except ValueError:
            require(False, "Изображение не удалось прочитать.")
        asset = save_image(db, board, match[1], data)
        return {key: item for key, item in {**value, "asset": asset}.items() if key != "src"}
    require(db.execute("SELECT 1 FROM board_assets WHERE board=? AND id=?", (board, value["asset"])).fetchone(),
            "Изображение недоступно на этой доске.")
    return value


def migrate_images(db):
    from .protocol import ApiError

    def convert(board, entry):
        if isinstance(entry, list):
            return [convert(board, item) for item in entry]
        if isinstance(entry, dict):
            if entry.get("type") == "image" and "src" in entry:
                try:
                    return canonical_image(db, board, entry)
                except ApiError:
                    # Keep older or malformed entries available for explicit recovery.
                    return entry
            if isinstance(entry.get("value"), dict):
                return {**entry, "value": convert(board, entry["value"])}
        return entry

    for table, field in (("objects", "value"), ("operations", "before"), ("operations", "after")):
        rows = db.execute(f"SELECT rowid,board,{field} FROM {table} WHERE {field} LIKE '%data:image/%'")
        for rowid, board, raw in rows:
            previous = json.loads(raw)
            updated = convert(board, previous)
            if updated != previous:
                db.execute(f"UPDATE {table} SET {field}=? WHERE rowid=?",
                           (json.dumps(updated, ensure_ascii=False, separators=(",", ":")), rowid))
