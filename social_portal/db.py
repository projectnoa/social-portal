"""SQLite storage. One connection shared by the web app and the background jobs."""

from __future__ import annotations

import sqlite3
import threading
from collections.abc import Iterator, Sequence
from contextlib import contextmanager
from pathlib import Path
from typing import Any

# Each entry upgrades the schema by one version (PRAGMA user_version). Never edit an
# entry that has shipped - append a new one instead.
MIGRATIONS: list[str] = [
    """
    CREATE TABLE settings (
        key   TEXT PRIMARY KEY,
        value TEXT NOT NULL
    );

    CREATE TABLE conversations (
        id                TEXT PRIMARY KEY,
        peer_id           TEXT,
        peer_username     TEXT,
        updated_time      INTEGER NOT NULL DEFAULT 0,
        last_inbound_at   INTEGER,
        last_outbound_at  INTEGER,
        last_message_at   INTEGER,
        last_snippet      TEXT,
        unread            INTEGER NOT NULL DEFAULT 0,
        reminder_sent_for INTEGER
    );

    CREATE TABLE messages (
        id              TEXT PRIMARY KEY,
        conversation_id TEXT NOT NULL REFERENCES conversations(id) ON DELETE CASCADE,
        direction       TEXT NOT NULL CHECK (direction IN ('in', 'out')),
        sender_id       TEXT,
        sender_username TEXT,
        text            TEXT NOT NULL DEFAULT '',
        attachments     TEXT NOT NULL DEFAULT '[]',
        created_at      INTEGER NOT NULL,
        detected_at     INTEGER NOT NULL,
        notified        INTEGER NOT NULL DEFAULT 0,   -- 0 waiting, 1 emailed, 2 no email
        source          TEXT NOT NULL DEFAULT 'instagram'
    );
    CREATE INDEX messages_by_conversation ON messages(conversation_id, created_at);
    CREATE INDEX messages_waiting ON messages(notified) WHERE notified = 0;

    CREATE TABLE posts (
        id                   INTEGER PRIMARY KEY,
        kind                 TEXT NOT NULL CHECK (kind IN ('image', 'carousel', 'reel', 'story')),
        caption              TEXT NOT NULL DEFAULT '',
        options              TEXT NOT NULL DEFAULT '{}',
        status               TEXT NOT NULL
                             CHECK (status IN ('draft', 'scheduled', 'publishing', 'published', 'failed')),
        scheduled_at         INTEGER,
        created_at           INTEGER NOT NULL,
        updated_at           INTEGER NOT NULL,
        attempts             INTEGER NOT NULL DEFAULT 0,
        last_error           TEXT,
        containers           TEXT,
        publish_requested_at INTEGER,
        ig_media_id          TEXT,
        permalink            TEXT,
        published_at         INTEGER,
        files_deleted        INTEGER NOT NULL DEFAULT 0
    );
    CREATE INDEX posts_due ON posts(status, scheduled_at);

    CREATE TABLE post_media (
        id            INTEGER PRIMARY KEY,
        post_id       INTEGER NOT NULL REFERENCES posts(id) ON DELETE CASCADE,
        position      INTEGER NOT NULL,
        role          TEXT NOT NULL CHECK (role IN ('item', 'cover')),
        media_type    TEXT NOT NULL CHECK (media_type IN ('image', 'video')),
        path          TEXT NOT NULL,
        original_name TEXT,
        content_type  TEXT NOT NULL,
        alt_text      TEXT NOT NULL DEFAULT '',
        width         INTEGER,
        height        INTEGER,
        duration      REAL,
        size          INTEGER,
        s3_key        TEXT
    );
    CREATE INDEX post_media_by_post ON post_media(post_id, role, position);

    CREATE TABLE activity (
        id      INTEGER PRIMARY KEY,
        at      INTEGER NOT NULL,
        kind    TEXT NOT NULL,
        level   TEXT NOT NULL DEFAULT 'info',
        message TEXT NOT NULL,
        link    TEXT
    );
    CREATE INDEX activity_by_time ON activity(at);

    CREATE TABLE stats (
        day         TEXT PRIMARY KEY,
        followers   INTEGER,
        follows     INTEGER,
        media_count INTEGER
    );
    """,
    # 2: "mark as seen" and answering by email
    """
    ALTER TABLE conversations ADD COLUMN dismissed_for INTEGER;  -- last_inbound_at when marked as seen
    ALTER TABLE conversations ADD COLUMN reply_token TEXT;       -- secret that ties emails to the conversation
    CREATE UNIQUE INDEX conversations_by_reply_token ON conversations(reply_token) WHERE reply_token IS NOT NULL;

    CREATE TABLE email_replies (
        message_id      TEXT PRIMARY KEY,
        received_at     INTEGER NOT NULL,
        sender          TEXT,
        conversation_id TEXT,
        status          TEXT NOT NULL,   -- sent | failed | rejected | dismissed
        detail          TEXT
    );
    """,
    # 3: copies of what people share in DMs; likes and comments on your posts
    """
    ALTER TABLE messages ADD COLUMN media_state TEXT;   -- pending | done | failed
    ALTER TABLE messages ADD COLUMN media_tries INTEGER NOT NULL DEFAULT 0;
    CREATE INDEX messages_media_pending ON messages(created_at) WHERE media_state = 'pending';

    CREATE TABLE ig_media (
        id             TEXT PRIMARY KEY,
        caption        TEXT NOT NULL DEFAULT '',
        media_type     TEXT,
        product_type   TEXT,
        permalink      TEXT,
        posted_at      INTEGER,
        like_count     INTEGER,
        comments_count INTEGER,
        likes_logged   INTEGER,              -- like count at the last activity log entry
        comments_seen  INTEGER,              -- comment count when the comments were last read
        picture_url    TEXT,
        thumb          TEXT,                 -- file name of the kept preview
        first_seen_at  INTEGER NOT NULL,
        updated_at     INTEGER NOT NULL
    );
    CREATE INDEX ig_media_by_time ON ig_media(posted_at);

    CREATE TABLE media_daily (
        media_id       TEXT NOT NULL REFERENCES ig_media(id) ON DELETE CASCADE,
        day            TEXT NOT NULL,
        like_count     INTEGER,
        comments_count INTEGER,
        PRIMARY KEY (media_id, day)
    );

    CREATE TABLE comments (
        id          TEXT PRIMARY KEY,
        media_id    TEXT NOT NULL REFERENCES ig_media(id) ON DELETE CASCADE,
        parent_id   TEXT,
        username    TEXT,
        text        TEXT NOT NULL DEFAULT '',
        created_at  INTEGER NOT NULL,
        detected_at INTEGER NOT NULL,
        like_count  INTEGER,
        hidden      INTEGER NOT NULL DEFAULT 0,
        mine        INTEGER NOT NULL DEFAULT 0,  -- written by this account
        initial     INTEGER NOT NULL DEFAULT 0   -- already there when tracking started
    );
    CREATE INDEX comments_by_time ON comments(created_at);
    CREATE INDEX comments_by_media ON comments(media_id, created_at);
    """,
]


class Database:
    def __init__(self, path: Path | str):
        self.path = str(path)
        if self.path != ":memory:":
            Path(self.path).parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.RLock()
        self._depth = 0
        self._conn = sqlite3.connect(self.path, check_same_thread=False, isolation_level=None)
        self._conn.row_factory = sqlite3.Row
        self._conn.execute("PRAGMA journal_mode = WAL")
        self._conn.execute("PRAGMA foreign_keys = ON")
        self._conn.execute("PRAGMA busy_timeout = 5000")
        self.migrate()

    def migrate(self) -> None:
        with self._lock:
            version = self._conn.execute("PRAGMA user_version").fetchone()[0]
            for number, script in enumerate(MIGRATIONS[version:], start=version + 1):
                self._conn.executescript(f"BEGIN;\n{script}\nPRAGMA user_version = {number};\nCOMMIT;")

    @property
    def schema_version(self) -> int:
        return self.scalar("PRAGMA user_version")

    def close(self) -> None:
        with self._lock:
            self._conn.close()

    def execute(self, sql: str, params: Sequence[Any] | dict[str, Any] = ()) -> sqlite3.Cursor:
        with self._lock:
            return self._conn.execute(sql, params)

    def query(self, sql: str, params: Sequence[Any] | dict[str, Any] = ()) -> list[sqlite3.Row]:
        with self._lock:
            return self._conn.execute(sql, params).fetchall()

    def one(self, sql: str, params: Sequence[Any] | dict[str, Any] = ()) -> sqlite3.Row | None:
        with self._lock:
            return self._conn.execute(sql, params).fetchone()

    def scalar(self, sql: str, params: Sequence[Any] | dict[str, Any] = ()) -> Any:
        row = self.one(sql, params)
        return None if row is None else row[0]

    @contextmanager
    def transaction(self) -> Iterator[Database]:
        with self._lock:
            outer = self._depth == 0
            if outer:
                self._conn.execute("BEGIN IMMEDIATE")
            self._depth += 1
            try:
                yield self
            except BaseException:
                self._depth -= 1
                if outer:
                    self._conn.execute("ROLLBACK")
                raise
            self._depth -= 1
            if outer:
                self._conn.execute("COMMIT")
