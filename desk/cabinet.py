import time
from datetime import datetime, timedelta, timezone
from urllib.parse import parse_qs

from .homework_files import homework_status
from .learning import profile
from .plan import plan_progress, read_plan
from .protocol import is_uuid, require, text_field

PAGE_SIZE = 24
MOSCOW_TZ = timezone(timedelta(hours=3))

BOARDS = """
    SELECT b.id,b.title,b.updated,a.student,s.name AS student_name,
           COALESCE(l.id,b.id) AS lesson, lb.title AS lesson_title,l.day
    FROM boards b LEFT JOIN board_students a ON a.board=b.id
    LEFT JOIN students s ON s.id=a.student
    LEFT JOIN lessons l ON l.id=(
        SELECT id FROM lessons WHERE board=b.id AND id!=board ORDER BY created DESC,id LIMIT 1
    )
    LEFT JOIN boards lb ON lb.id=l.id
    WHERE NOT EXISTS (SELECT 1 FROM lessons child WHERE child.id=b.id AND child.board!=b.id)
"""
LESSONS = """
    SELECT l.id,b.title,b.updated,l.day,a.student,s.name AS student_name,root.title AS board_title
    FROM lessons l JOIN boards b ON b.id=l.id JOIN boards root ON root.id=l.board
    LEFT JOIN board_students a ON a.board=l.board LEFT JOIN students s ON s.id=a.student
    WHERE l.id!=l.board
"""
HOMEWORK = """
    SELECT h.id,h.board,h.student,h.text,h.due,h.completed,h.lesson,l.day,s.name AS student_name,
           a.student IS NOT NULL AS assigned, s.archived,
           COALESCE(lb.title,b.title) AS title,
           (SELECT name FROM homework_files f WHERE f.homework=h.id AND f.attempt IS NULL
            ORDER BY f.rowid LIMIT 1) AS material_name,
           (SELECT status FROM homework_attempts t WHERE t.homework=h.id AND t.status!='draft'
            ORDER BY t.submitted DESC,t.rowid DESC LIMIT 1) AS submission_status
    FROM homework h LEFT JOIN board_students a ON a.board=h.board AND a.student=h.student
    JOIN boards b ON b.id=h.board JOIN students s ON s.id=h.student
    LEFT JOIN lessons l ON l.id=h.lesson LEFT JOIN boards lb ON lb.id=l.id
"""
STUDENTS = """
    SELECT s.id,s.name,s.username,s.password IS NOT NULL AS active,r.id AS password_reset,
           COALESCE(p.subject,'') AS subject,
           (SELECT b.id FROM boards b JOIN board_students a ON a.board=b.id
            WHERE a.student=s.id ORDER BY b.updated DESC,b.id LIMIT 1) AS recent_board
    FROM students s LEFT JOIN student_profiles p ON p.student=s.id
    LEFT JOIN password_reset_requests r ON r.student=s.id
    WHERE s.archived=0
"""
SCHEDULE = """
    SELECT e.id,e.student,s.name AS student_name,e.board,
           CASE WHEN a.student=e.student THEN b.title ELSE NULL END AS board_title,
           e.starts_at,e.weekday,e.time_hm AS time,e.duration_minutes,
           e.topic,e.note
    FROM schedule_entries e
    JOIN students s ON s.id=e.student
    LEFT JOIN boards b ON b.id=e.board
    LEFT JOIN board_students a ON a.board=e.board
    WHERE s.archived=0
"""


def moscow_midnight(now=None):
    moment = int(time.time()) if now is None else int(now)
    current = datetime.fromtimestamp(moment, MOSCOW_TZ)
    return current.replace(hour=0, minute=0, second=0, microsecond=0)


def next_weekly_occurrence(weekday, time_hm, midnight):
    hour, minute = (int(part) for part in time_hm.split(":"))
    days_ahead = (weekday - midnight.isoweekday()) % 7
    target = midnight.date() + timedelta(days=days_ahead)
    return int(datetime(target.year, target.month, target.day, hour, minute, tzinfo=MOSCOW_TZ).timestamp())


def schedule_occurrences(db, now=None, conditions=(), include_past_dated=False):
    midnight = moscow_midnight(now)
    midnight_ts = int(midnight.timestamp())
    parts, params = [], []
    for clause, value in conditions:
        parts.append(clause)
        params.append(value)
    if not include_past_dated:
        parts.append("(starts_at IS NULL OR starts_at>=?)")
        params.append(midnight_ts)
    where = " WHERE " + " AND ".join(parts) if parts else ""
    rows = [dict(row) for row in db.execute(f"SELECT * FROM ({SCHEDULE}){where}", params)]
    if not rows:
        return []
    for item in rows:
        if item["starts_at"] is not None:
            item["occurs_at"] = item["starts_at"]
        else:
            item["occurs_at"] = next_weekly_occurrence(item["weekday"], item["time"], midnight)
    placeholders = ",".join("?" * len(rows))
    links = {
        (row["entry"], row["occurs_at"]): row["lesson"]
        for row in db.execute(
            f"SELECT entry,occurs_at,lesson FROM schedule_lessons WHERE entry IN ({placeholders})",
            [item["id"] for item in rows],
        )
    }
    for item in rows:
        item["lesson"] = links.get((item["id"], item["occurs_at"]))
    rows.sort(key=lambda item: (item["occurs_at"], item["id"]))
    return rows


def _with_plan_progress(db, items):
    progress = plan_progress(db, [item["id"] for item in items])
    for item in items:
        item["progress"] = progress.get(item["id"])
    return items


def _with_homework_status(items):
    for item in items:
        item["status"] = homework_status(item["completed"], item.get("submission_status"))
    return items


def cabinet_data(db, query, student):
    values = parse_qs(query)
    get = lambda key, default="": values.get(key, [default])[0]
    section = get("section", "today")
    teacher = student is None
    allowed = {"today", "boards", "lessons", "homework", "profile", "plan"}
    if teacher:
        allowed.add("students")
    require(section in allowed)
    page = get("page", "1")
    require(page.isascii() and page.isdigit() and 1 <= len(page) <= 5 and int(page) > 0)
    q, person, subject, status = (get(key) for key in ("q", "person", "subject", "status"))
    require(all(text_field(value, 160, allow_empty=True) for value in (q, person, subject, status)))
    require(status in ("", "open", "overdue", "review", "done"))
    db.create_function("search_key", 1, lambda value: (value or "").casefold())
    student_id = student["id"] if student else ""
    scope = student_id or person
    now = int(time.time())

    def select(source, conditions, order, limit=PAGE_SIZE + 1, offset=0):
        parts, params = [], []
        for clause, value in conditions:
            parts.append(clause)
            params.append(value)
        where = " WHERE " + " AND ".join(parts) if parts else ""
        return [dict(row) for row in db.execute(
            f"SELECT * FROM ({source}){where} ORDER BY {order} LIMIT ? OFFSET ?",
            (*params, limit, offset),
        )]

    owned = []
    if scope:
        if student or is_uuid(scope):
            owned = [("student=?", scope)]
        else:
            owned = [("instr(search_key(student_name),?)>0", scope.strip().casefold())]
    homework_scope = owned + ([("assigned=?", 1)] if student else [])
    upcoming = owned + [("assigned=?", 1), ("archived=?", 0), ("completed=?", 0)]
    if section == "today":
        result = {
            "recent": next(iter(select(BOARDS, owned, "updated DESC,id", 1)), None),
            "homework": _with_homework_status(select(HOMEWORK, upcoming + [("due>=?", now)], "due,id", 3)),
            "overdue": _with_homework_status(select(HOMEWORK, upcoming + [("due<?", now)], "due DESC,id", 3)),
            "resets": select(STUDENTS, [("(password_reset IS NOT NULL)=?", 1)], "name,id", 5) if teacher else [],
        }
        if teacher:
            student_conditions = []
            if scope:
                if is_uuid(scope):
                    student_conditions = [("id=?", scope)]
                else:
                    student_conditions = [("instr(search_key(name),?)>0", scope.strip().casefold())]
            student_rows = select(STUDENTS, student_conditions, "search_key(name),id", offset=(int(page) - 1) * PAGE_SIZE)
            result["schedule"] = schedule_occurrences(db, now=now, conditions=owned)
            result["students"] = _with_plan_progress(db, student_rows[:PAGE_SIZE])
            result["students_more"] = len(student_rows) > PAGE_SIZE
        return result
    if section == "plan":
        require(is_uuid(scope))
        return {"plan": read_plan(db, scope)}
    if section == "profile":
        return profile(db) if teacher else {}
    sources = {
        "boards": (BOARDS, "updated DESC,id", "title||' '||COALESCE(student_name,'')"),
        "lessons": (LESSONS, "day DESC,updated DESC,id", "title||' '||day||' '||board_title"),
        "homework": (HOMEWORK, "completed,due,id", "title||' '||text||' '||student_name||' '||COALESCE(material_name,'')"),
        "students": (STUDENTS, "search_key(name),id", "name||' '||username"),
    }
    source, order, search = sources[section]
    conditions = [] if section == "students" else (homework_scope if section == "homework" else owned)
    if q.strip():
        conditions.append((f"instr(search_key({search}),?)>0", q.strip().casefold()))
    if section == "students" and subject.strip():
        conditions.append(("instr(search_key(subject),?)>0", subject.strip().casefold()))
    if section == "homework":
        for key, comparison in (("from", "due>=?"), ("before", "due<?")):
            bound = get(key)
            if bound:
                require(len(bound) <= 13 and bound.removeprefix("-").isascii() and bound.removeprefix("-").isdigit())
                conditions.append((comparison, int(bound)))
    if section == "homework" and status in ("open", "overdue", "review") and teacher:
        conditions.extend([("assigned=?", 1), ("archived=?", 0)])
    if section == "homework" and status:
        conditions.append(("completed=?", int(status == "done")))
        if status == "review":
            conditions.append(("submission_status=?", "submitted"))
        if status == "overdue":
            conditions.append(("due<?", now))
    items = select(source, conditions, order, offset=(int(page) - 1) * PAGE_SIZE)
    page_items = items[:PAGE_SIZE]
    if section == "homework":
        _with_homework_status(page_items)
    elif section == "students":
        _with_plan_progress(db, page_items)
    return {"items": page_items, "more": len(items) > PAGE_SIZE}
