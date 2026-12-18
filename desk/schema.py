DATABASE_VERSION = 13

SCHOOL_SCHEMA = """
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
"""

MIGRATIONS = {
    3: """
        CREATE TABLE board_assets (
            board TEXT NOT NULL REFERENCES boards(id) ON DELETE CASCADE,
            id TEXT NOT NULL,
            mime TEXT NOT NULL,
            data BLOB NOT NULL,
            PRIMARY KEY (board, id)
        );
    """,
    4: """
        CREATE TABLE lessons (
            id TEXT PRIMARY KEY REFERENCES boards(id) ON DELETE CASCADE,
            board TEXT NOT NULL REFERENCES boards(id) ON DELETE CASCADE,
            day TEXT NOT NULL,
            created INTEGER NOT NULL
        );
        CREATE INDEX lessons_board ON lessons(board, created);
        CREATE TABLE student_profiles (
            student TEXT PRIMARY KEY REFERENCES students(id) ON DELETE CASCADE,
            subject TEXT NOT NULL,
            level TEXT NOT NULL,
            goals TEXT NOT NULL,
            notes TEXT NOT NULL
        );
        ALTER TABLE homework ADD COLUMN lesson TEXT REFERENCES lessons(id) ON DELETE CASCADE;
        ALTER TABLE homework ADD COLUMN completed INTEGER NOT NULL DEFAULT 0;
    """,
    5: """
        ALTER TABLE students ADD COLUMN reminder_channel TEXT NOT NULL DEFAULT 'off';
        ALTER TABLE students ADD COLUMN telegram_chat TEXT;
        ALTER TABLE students ADD COLUMN whatsapp_phone TEXT;
        UPDATE students SET reminder_channel='sms' WHERE phone IS NOT NULL;
        ALTER TABLE phone_challenges ADD COLUMN channel TEXT NOT NULL DEFAULT 'sms';
        CREATE TABLE telegram_enrollment (
            student TEXT PRIMARY KEY REFERENCES students(id) ON DELETE CASCADE,
            token TEXT NOT NULL UNIQUE,
            expires INTEGER NOT NULL
        );
        CREATE UNIQUE INDEX student_telegram_chat ON students(telegram_chat);
    """,
    6: """
        CREATE TABLE password_reset_requests (
            id TEXT PRIMARY KEY,
            student TEXT NOT NULL UNIQUE REFERENCES students(id) ON DELETE CASCADE
        );
    """,
    7: """
        CREATE TABLE study_plans (
            student TEXT PRIMARY KEY REFERENCES students(id) ON DELETE CASCADE,
            revision INTEGER NOT NULL,
            topics TEXT NOT NULL
        );
    """,
    8: """
        ALTER TABLE students ADD COLUMN archived INTEGER NOT NULL DEFAULT 0;
        CREATE TABLE homework_attempts (
            id TEXT PRIMARY KEY,
            homework TEXT NOT NULL REFERENCES homework(id) ON DELETE CASCADE,
            submitted INTEGER NOT NULL DEFAULT 0,
            comment TEXT NOT NULL DEFAULT '',
            review TEXT NOT NULL DEFAULT '',
            status TEXT NOT NULL DEFAULT 'draft',
            updated INTEGER NOT NULL
        );
        CREATE INDEX homework_attempts_task ON homework_attempts(homework,status);
        CREATE TABLE homework_files (
            id TEXT PRIMARY KEY,
            homework TEXT NOT NULL REFERENCES homework(id) ON DELETE CASCADE,
            attempt TEXT REFERENCES homework_attempts(id) ON DELETE CASCADE,
            name TEXT NOT NULL,
            mime TEXT NOT NULL,
            size INTEGER NOT NULL,
            checksum TEXT NOT NULL,
            data BLOB NOT NULL
        );
        CREATE INDEX homework_files_task ON homework_files(homework);
    """,
    9: """
        ALTER TABLE homework ADD COLUMN revision INTEGER NOT NULL DEFAULT 0;
        ALTER TABLE homework_attempts ADD COLUMN review_due INTEGER;
    """,
    10: """
        CREATE TABLE self_study_tracks (
            id TEXT PRIMARY KEY,
            title TEXT NOT NULL,
            goal TEXT NOT NULL DEFAULT '',
            position INTEGER NOT NULL,
            revision INTEGER NOT NULL DEFAULT 0,
            updated INTEGER NOT NULL
        );
        CREATE TABLE self_study_topics (
            id TEXT PRIMARY KEY,
            track TEXT NOT NULL REFERENCES self_study_tracks(id) ON DELETE CASCADE,
            position INTEGER NOT NULL,
            title TEXT NOT NULL,
            description TEXT NOT NULL DEFAULT '',
            notes TEXT NOT NULL DEFAULT '',
            next_step TEXT NOT NULL DEFAULT '',
            status TEXT NOT NULL,
            due TEXT
        );
        CREATE INDEX self_study_topics_track ON self_study_topics(track, position);
        CREATE TABLE self_study_materials (
            id TEXT PRIMARY KEY,
            topic TEXT REFERENCES self_study_topics(id) ON DELETE SET NULL,
            kind TEXT NOT NULL,
            title TEXT NOT NULL,
            description TEXT NOT NULL DEFAULT '',
            url TEXT,
            name TEXT,
            mime TEXT,
            size INTEGER,
            checksum TEXT,
            data BLOB,
            created INTEGER NOT NULL
        );
        CREATE INDEX self_study_materials_topic ON self_study_materials(topic);
    """,
    11: """
        ALTER TABLE homework_files ADD COLUMN author TEXT NOT NULL DEFAULT 'teacher';
        ALTER TABLE homework_files ADD COLUMN created INTEGER NOT NULL DEFAULT 0;
        UPDATE homework_files
        SET author = CASE WHEN attempt IS NULL THEN 'teacher' ELSE 'student' END,
            created = CASE
                WHEN attempt IS NULL THEN 0
                ELSE COALESCE((SELECT updated FROM homework_attempts WHERE id = homework_files.attempt), 0)
            END;
        ALTER TABLE homework_attempts ADD COLUMN version INTEGER NOT NULL DEFAULT 0;
        UPDATE homework_attempts
        SET version = (
            SELECT count(*) FROM homework_attempts b
            WHERE b.homework = homework_attempts.homework
              AND (
                (CASE WHEN b.status = 'draft' THEN 1 ELSE 0 END)
                    < (CASE WHEN homework_attempts.status = 'draft' THEN 1 ELSE 0 END)
                OR (
                    (CASE WHEN b.status = 'draft' THEN 1 ELSE 0 END)
                        = (CASE WHEN homework_attempts.status = 'draft' THEN 1 ELSE 0 END)
                    AND (
                        b.submitted < homework_attempts.submitted
                        OR (b.submitted = homework_attempts.submitted AND b.rowid <= homework_attempts.rowid)
                    )
                )
              )
        );
    """,
    12: """
        CREATE TABLE guest_links (
            id TEXT PRIMARY KEY,
            board TEXT NOT NULL REFERENCES boards(id) ON DELETE CASCADE,
            lesson TEXT REFERENCES lessons(id) ON DELETE CASCADE,
            mode TEXT NOT NULL CHECK(mode IN ('edit', 'view')),
            token TEXT NOT NULL UNIQUE,
            created INTEGER NOT NULL,
            CHECK(lesson IS NULL OR lesson != board)
        );
        CREATE INDEX guest_links_board ON guest_links(board, created);
        CREATE INDEX boards_invite ON boards(invite);
    """,
    13: """
        CREATE TABLE schedule_entries (
            id TEXT PRIMARY KEY,
            student TEXT NOT NULL REFERENCES students(id) ON DELETE CASCADE,
            board TEXT REFERENCES boards(id) ON DELETE SET NULL,
            starts_at INTEGER,
            weekday INTEGER,
            time_hm TEXT,
            duration_minutes INTEGER NOT NULL,
            topic TEXT NOT NULL DEFAULT '',
            note TEXT NOT NULL DEFAULT '',
            created INTEGER NOT NULL,
            updated INTEGER NOT NULL,
            CHECK (
                (starts_at IS NOT NULL AND weekday IS NULL AND time_hm IS NULL)
                OR (starts_at IS NULL AND weekday IS NOT NULL AND weekday BETWEEN 1 AND 7 AND time_hm IS NOT NULL)
            )
        );
        CREATE INDEX schedule_entries_student ON schedule_entries(student);
        CREATE TABLE schedule_lessons (
            entry TEXT NOT NULL REFERENCES schedule_entries(id) ON DELETE CASCADE,
            occurs_at INTEGER NOT NULL,
            lesson TEXT NOT NULL REFERENCES lessons(id) ON DELETE CASCADE,
            PRIMARY KEY (entry, occurs_at)
        );
        CREATE INDEX schedule_lessons_lesson ON schedule_lessons(lesson);
    """,
}
