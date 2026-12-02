DATABASE_VERSION = 2

SCHOOL_SCHEMA = """
BEGIN IMMEDIATE;
CREATE TABLE IF NOT EXISTS students (
    id TEXT PRIMARY KEY,
    name TEXT NOT NULL,
    username TEXT NOT NULL UNIQUE,
    password TEXT,
    enrollment TEXT UNIQUE,
    enrollment_until INTEGER,
    phone TEXT
);
CREATE TABLE IF NOT EXISTS student_sessions (
    token TEXT PRIMARY KEY,
    student TEXT NOT NULL REFERENCES students(id) ON DELETE CASCADE,
    expires INTEGER NOT NULL
);
CREATE INDEX IF NOT EXISTS student_sessions_student ON student_sessions(student);
CREATE TABLE IF NOT EXISTS board_students (
    board TEXT PRIMARY KEY REFERENCES boards(id) ON DELETE CASCADE,
    student TEXT NOT NULL REFERENCES students(id) ON DELETE CASCADE
);
CREATE INDEX IF NOT EXISTS board_students_student ON board_students(student);
CREATE TABLE IF NOT EXISTS board_notes (
    board TEXT PRIMARY KEY REFERENCES boards(id) ON DELETE CASCADE,
    text TEXT NOT NULL,
    revision TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS phone_challenges (
    student TEXT PRIMARY KEY REFERENCES students(id) ON DELETE CASCADE,
    phone TEXT NOT NULL,
    secret TEXT NOT NULL,
    expires INTEGER NOT NULL,
    attempts INTEGER NOT NULL
);
CREATE TABLE IF NOT EXISTS sms_requests (
    student TEXT NOT NULL REFERENCES students(id) ON DELETE CASCADE,
    phone_hash TEXT NOT NULL,
    sent_at INTEGER NOT NULL
);
CREATE INDEX IF NOT EXISTS sms_requests_time ON sms_requests(sent_at);
CREATE TABLE IF NOT EXISTS homework (
    id TEXT PRIMARY KEY,
    board TEXT NOT NULL REFERENCES boards(id) ON DELETE CASCADE,
    student TEXT NOT NULL REFERENCES students(id) ON DELETE CASCADE,
    text TEXT NOT NULL,
    due INTEGER NOT NULL,
    reminder TEXT NOT NULL DEFAULT 'pending',
    claim_at INTEGER
);
CREATE INDEX IF NOT EXISTS homework_board ON homework(board, student, due);
CREATE INDEX IF NOT EXISTS homework_reminder ON homework(reminder, due);
PRAGMA user_version=2;
COMMIT;
"""
