"""Per-student learning route. Replace the ordered topics in one transaction."""
import json

from .protocol import ApiError, is_uuid, require, text_field

MAX_TOPICS = 100


def read_plan(db, student):
    row = db.execute("SELECT revision,topics FROM study_plans WHERE student=?", (student,)).fetchone()
    if row is None:
        return {"revision": 0, "topics": []}
    return {"revision": row["revision"], "topics": json.loads(row["topics"])}


def summarize_plan(topics):
    if not topics:
        return None
    done = sum(1 for item in topics if item.get("status") == "done")
    current = next((item["title"] for item in topics if item.get("status") == "current"), None)
    return {"done": done, "total": len(topics), "current_title": current}


def plan_progress(db, student_ids):
    ids = list(dict.fromkeys(student_ids))
    if not ids:
        return {}
    placeholders = ",".join("?" * len(ids))
    rows = db.execute(
        f"SELECT student, topics FROM study_plans WHERE student IN ({placeholders})",
        ids,
    )
    result = {}
    for row in rows:
        summary = summarize_plan(json.loads(row["topics"]))
        if summary is not None:
            result[row["student"]] = summary
    return result


def validate_plan(data):
    revision, topics = data.get("revision"), data.get("topics")
    require(type(revision) is int and revision >= 0)
    require(isinstance(topics, list) and len(topics) <= MAX_TOPICS, "В плане может быть до 100 тем.")
    seen = set()
    current = 0
    for item in topics:
        require(isinstance(item, dict) and set(item) == {"id", "title", "description", "status"})
        require(is_uuid(item["id"]) and item["id"] not in seen)
        seen.add(item["id"])
        require(text_field(item["title"], 100), "Укажите название темы до 100 символов.")
        require(text_field(item["description"], 1500, allow_empty=True), "Сократите описание до 1500 символов.")
        item["title"] = item["title"].strip()
        item["description"] = item["description"].strip()
        require(item["status"] in ("done", "current", "next"))
        current += item["status"] == "current"
    require(current <= 1, "Выберите одну текущую тему.")
    if not current:
        for item in topics:
            if item["status"] == "next":
                item["status"] = "current"
                break

    return revision, topics


def save_plan(db, student, data):
    revision, topics = validate_plan(data)
    db.execute("BEGIN IMMEDIATE")
    if not db.execute("SELECT 1 FROM students WHERE id=?", (student,)).fetchone():
        raise ApiError(404, "Ученик не найден.")
    saved = read_plan(db, student)
    if saved["revision"] != revision:
        raise ApiError(409, "План изменился в другой вкладке. Откройте вкладку «План» заново.")
    db.execute(
        """INSERT INTO study_plans(student,revision,topics) VALUES (?,?,?)
           ON CONFLICT(student) DO UPDATE SET revision=excluded.revision,topics=excluded.topics""",
        (student, revision + 1, json.dumps(topics, ensure_ascii=False)),
    )
    return {"revision": revision + 1, "topics": topics}
