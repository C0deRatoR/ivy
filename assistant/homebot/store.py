import sqlite3
import time


class Store:
    """Notes, reminders and memories in SQLite. Notes, reminders and inbox rows belong to one chat
    ("telegram:123"); memories belong to the owner and are shared by every chat."""

    def __init__(self, path: str) -> None:
        self.db = sqlite3.connect(path)
        self.db.executescript(
            """
            CREATE TABLE IF NOT EXISTS notes (
                id INTEGER PRIMARY KEY,
                chat_key TEXT NOT NULL,
                text TEXT NOT NULL,
                created_at REAL NOT NULL
            );
            CREATE TABLE IF NOT EXISTS reminders (
                id INTEGER PRIMARY KEY,
                chat_key TEXT NOT NULL,
                text TEXT NOT NULL,
                due_at REAL NOT NULL,
                sent INTEGER NOT NULL DEFAULT 0
            );
            CREATE INDEX IF NOT EXISTS reminders_due ON reminders (sent, due_at);
            CREATE TABLE IF NOT EXISTS schedules (
                id INTEGER PRIMARY KEY,
                chat_key TEXT NOT NULL,
                task TEXT NOT NULL,
                at TEXT NOT NULL,
                days TEXT NOT NULL,
                next_run REAL NOT NULL
            );
            CREATE TABLE IF NOT EXISTS conversations (
                chat_key TEXT PRIMARY KEY,
                messages TEXT NOT NULL,
                last_active REAL NOT NULL
            );
            CREATE TABLE IF NOT EXISTS watches (
                id INTEGER PRIMARY KEY,
                chat_key TEXT NOT NULL,
                entity_id TEXT NOT NULL,
                state TEXT,
                created_at REAL NOT NULL
            );
            CREATE TABLE IF NOT EXISTS alert_log (
                id INTEGER PRIMARY KEY,
                text TEXT NOT NULL,
                created_at REAL NOT NULL
            );
            CREATE TABLE IF NOT EXISTS memories (
                id INTEGER PRIMARY KEY,
                text TEXT NOT NULL,
                created_at REAL NOT NULL
            );
            CREATE TABLE IF NOT EXISTS inbox (
                id INTEGER PRIMARY KEY,
                chat_key TEXT NOT NULL,
                text TEXT NOT NULL,
                created_at REAL NOT NULL
            );
            -- Every request and reply, for recall. Full-text indexed; the rest is only stored.
            CREATE VIRTUAL TABLE IF NOT EXISTS history USING fts5(text, who UNINDEXED, chat_key UNINDEXED, at UNINDEXED);
            -- A scheduled task's last report, so the next run can say only what's new.
            CREATE TABLE IF NOT EXISTS schedule_reports (
                schedule_id INTEGER PRIMARY KEY,
                text TEXT NOT NULL
            );
            -- One row per model call, to check against the provider's bill.
            CREATE TABLE IF NOT EXISTS usage (
                id INTEGER PRIMARY KEY,
                at REAL NOT NULL,
                chat_key TEXT NOT NULL,
                model TEXT NOT NULL,
                input_tokens INTEGER NOT NULL,
                output_tokens INTEGER NOT NULL
            );
            -- Every tool call: what ran, and whether the user said yes ("yes"), a rule allowed it
            -- ("rule"), it needed no yes ("auto") or the user declined ("no").
            CREATE TABLE IF NOT EXISTS actions (
                id INTEGER PRIMARY KEY,
                at REAL NOT NULL,
                chat_key TEXT NOT NULL,
                tool TEXT NOT NULL,
                args TEXT NOT NULL,
                outcome TEXT NOT NULL,
                how TEXT NOT NULL
            );
            CREATE INDEX IF NOT EXISTS actions_tool ON actions (tool, at);
            -- Tools the user let Ivy run without asking, a few times a day.
            CREATE TABLE IF NOT EXISTS allows (
                id INTEGER PRIMARY KEY,
                tool TEXT NOT NULL UNIQUE,
                per_day INTEGER NOT NULL CHECK (per_day BETWEEN 1 AND 10),
                created_at REAL NOT NULL
            );
            """
        )
        # Added after the first release: a watch can run a task instead of only alerting.
        if "task" not in {row[1] for row in self.db.execute("PRAGMA table_info(watches)")}:
            with self.db:
                self.db.execute("ALTER TABLE watches ADD COLUMN task TEXT")
        # Added later: a memory is a fact about the user or a rule they set ("always ask before ...").
        if "kind" not in {row[1] for row in self.db.execute("PRAGMA table_info(memories)")}:
            with self.db:
                self.db.execute("ALTER TABLE memories ADD COLUMN kind TEXT NOT NULL DEFAULT 'fact'")

    def add_note(self, chat_key: str, text: str) -> None:
        with self.db:
            self.db.execute(
                "INSERT INTO notes (chat_key, text, created_at) VALUES (?, ?, ?)",
                (chat_key, text, time.time()),
            )

    def list_notes(self, chat_key: str) -> list[tuple[float, str]]:
        return self.db.execute(
            "SELECT created_at, text FROM notes WHERE chat_key = ? ORDER BY id DESC LIMIT 50",
            (chat_key,),
        ).fetchall()

    def add_reminder(self, chat_key: str, text: str, due_at: float) -> None:
        with self.db:
            self.db.execute(
                "INSERT INTO reminders (chat_key, text, due_at) VALUES (?, ?, ?)",
                (chat_key, text, due_at),
            )

    def due_reminders(self, now: float) -> list[tuple[int, str, str]]:
        return self.db.execute(
            "SELECT id, chat_key, text FROM reminders WHERE sent = 0 AND due_at <= ?",
            (now,),
        ).fetchall()

    def mark_sent(self, reminder_id: int) -> None:
        with self.db:
            self.db.execute("UPDATE reminders SET sent = 1 WHERE id = ?", (reminder_id,))

    def add_schedule(self, chat_key: str, task: str, at: str, days: str, next_run: float) -> int:
        """at is local "HH:MM"; days is comma-separated weekday names ("mon,tue")."""
        with self.db:
            cur = self.db.execute(
                "INSERT INTO schedules (chat_key, task, at, days, next_run) VALUES (?, ?, ?, ?, ?)",
                (chat_key, task, at, days, next_run),
            )
        return int(cur.lastrowid or 0)

    def schedules(self, chat_key: str) -> list[tuple[int, str, str, str, float]]:
        return self.db.execute(
            "SELECT id, task, at, days, next_run FROM schedules WHERE chat_key = ? ORDER BY id", (chat_key,)
        ).fetchall()

    def delete_schedule(self, chat_key: str, schedule_id: int) -> bool:
        with self.db:
            cur = self.db.execute("DELETE FROM schedules WHERE id = ? AND chat_key = ?", (schedule_id, chat_key))
            if cur.rowcount:
                self.db.execute("DELETE FROM schedule_reports WHERE schedule_id = ?", (schedule_id,))
        return cur.rowcount > 0

    def last_report(self, schedule_id: int) -> str | None:
        row = self.db.execute("SELECT text FROM schedule_reports WHERE schedule_id = ?", (schedule_id,)).fetchone()
        return row[0] if row else None

    def set_report(self, schedule_id: int, text: str) -> None:
        with self.db:
            self.db.execute("INSERT OR REPLACE INTO schedule_reports (schedule_id, text) VALUES (?, ?)", (schedule_id, text))

    def due_schedules(self, now: float) -> list[tuple[int, str, str, str, str, float]]:
        return self.db.execute(
            "SELECT id, chat_key, task, at, days, next_run FROM schedules WHERE next_run <= ?", (now,)
        ).fetchall()

    def set_next_run(self, schedule_id: int, next_run: float) -> None:
        with self.db:
            self.db.execute("UPDATE schedules SET next_run = ? WHERE id = ?", (next_run, schedule_id))

    def save_conversation(self, chat_key: str, messages: str, last_active: float) -> None:
        """messages is the chat history as JSON."""
        with self.db:
            self.db.execute(
                "INSERT OR REPLACE INTO conversations (chat_key, messages, last_active) VALUES (?, ?, ?)",
                (chat_key, messages, last_active),
            )

    def load_conversation(self, chat_key: str) -> tuple[str, float] | None:
        return self.db.execute(
            "SELECT messages, last_active FROM conversations WHERE chat_key = ?", (chat_key,)
        ).fetchone()

    def delete_conversation(self, chat_key: str) -> None:
        with self.db:
            self.db.execute("DELETE FROM conversations WHERE chat_key = ?", (chat_key,))

    def add_watch(self, chat_key: str, entity_id: str, state: str | None, task: str | None = None) -> int:
        """state: the state to alert on, or None for any change. task: what Ivy does then, or None to
        only say so."""
        with self.db:
            cur = self.db.execute(
                "INSERT INTO watches (chat_key, entity_id, state, task, created_at) VALUES (?, ?, ?, ?, ?)",
                (chat_key, entity_id, state, task, time.time()),
            )
        return int(cur.lastrowid or 0)

    def watches(self, chat_key: str | None = None) -> list[tuple[int, str, str, str | None, str | None]]:
        """(id, chat_key, entity_id, state, task), for one chat or all of them."""
        if chat_key is None:
            return self.db.execute("SELECT id, chat_key, entity_id, state, task FROM watches ORDER BY id").fetchall()
        return self.db.execute(
            "SELECT id, chat_key, entity_id, state, task FROM watches WHERE chat_key = ? ORDER BY id", (chat_key,)
        ).fetchall()

    def delete_watch(self, chat_key: str, watch_id: int) -> bool:
        with self.db:
            cur = self.db.execute("DELETE FROM watches WHERE id = ? AND chat_key = ?", (watch_id, chat_key))
        return cur.rowcount > 0

    def log_alert(self, text: str) -> None:
        with self.db:
            self.db.execute("INSERT INTO alert_log (text, created_at) VALUES (?, ?)", (text, time.time()))

    def last_alert(self, *texts: str) -> str | None:
        """Whichever of these alert texts was logged last, or None if none was."""
        marks = ",".join("?" * len(texts))
        row = self.db.execute(f"SELECT text FROM alert_log WHERE text IN ({marks}) ORDER BY id DESC LIMIT 1", texts).fetchone()
        return row[0] if row else None

    def alerts_since(self, since: float) -> list[tuple[float, str]]:
        return self.db.execute(
            "SELECT created_at, text FROM alert_log WHERE created_at >= ? ORDER BY id LIMIT 100", (since,)
        ).fetchall()

    def add_memory(self, text: str, kind: str = "fact") -> int:
        """kind: "fact" or "rule"."""
        with self.db:
            cur = self.db.execute(
                "INSERT INTO memories (text, kind, created_at) VALUES (?, ?, ?)", (text, kind, time.time())
            )
        return int(cur.lastrowid or 0)

    def forget_memory(self, memory_id: int) -> bool:
        with self.db:
            return self.db.execute("DELETE FROM memories WHERE id = ?", (memory_id,)).rowcount > 0

    def memories(self, kind: str = "fact") -> list[tuple[int, str]]:
        return self.db.execute("SELECT id, text FROM memories WHERE kind = ? ORDER BY id", (kind,)).fetchall()

    def log_action(self, chat_key: str, tool: str, args: str, outcome: str, how: str) -> None:
        with self.db:
            self.db.execute(
                "INSERT INTO actions (at, chat_key, tool, args, outcome, how) VALUES (?, ?, ?, ?, ?, ?)",
                (time.time(), chat_key, tool, args, outcome, how),
            )

    def actions_since(self, since: float, limit: int = 50) -> list[tuple[float, str, str, str, str, str]]:
        """(at, chat_key, tool, args, outcome, how), newest first."""
        return self.db.execute(
            "SELECT at, chat_key, tool, args, outcome, how FROM actions WHERE at >= ? ORDER BY id DESC LIMIT ?",
            (since, limit),
        ).fetchall()

    def count_actions(self, tool: str, how: str, since: float) -> int:
        return int(self.db.execute(
            "SELECT COUNT(*) FROM actions WHERE tool = ? AND how = ? AND at >= ?", (tool, how, since)
        ).fetchone()[0])

    def add_allow(self, tool: str, per_day: int) -> int:
        """Replaces an earlier allow for the same tool."""
        with self.db:
            self.db.execute(
                "INSERT INTO allows (tool, per_day, created_at) VALUES (?, ?, ?) "
                "ON CONFLICT (tool) DO UPDATE SET per_day = excluded.per_day, created_at = excluded.created_at",
                (tool, per_day, time.time()),
            )
        return int(self.db.execute("SELECT id FROM allows WHERE tool = ?", (tool,)).fetchone()[0])

    def allows(self) -> list[tuple[int, str, int]]:
        return self.db.execute("SELECT id, tool, per_day FROM allows ORDER BY id").fetchall()

    def delete_allow(self, allow_id: int) -> bool:
        with self.db:
            return self.db.execute("DELETE FROM allows WHERE id = ?", (allow_id,)).rowcount > 0

    def add_usage(self, chat_key: str, model: str, input_tokens: int, output_tokens: int) -> None:
        with self.db:
            self.db.execute(
                "INSERT INTO usage (at, chat_key, model, input_tokens, output_tokens) VALUES (?, ?, ?, ?, ?)",
                (time.time(), chat_key, model, input_tokens, output_tokens),
            )

    def add_inbox(self, chat_key: str, text: str) -> None:
        """Queue a message for the app, which polls for it."""
        with self.db:
            self.db.execute(
                "INSERT INTO inbox (chat_key, text, created_at) VALUES (?, ?, ?)",
                (chat_key, text, time.time()),
            )

    def inbox_after(self, chat_key: str, after_id: int) -> list[tuple[int, str, float]]:
        return self.db.execute(
            "SELECT id, text, created_at FROM inbox WHERE chat_key = ? AND id > ? ORDER BY id LIMIT 100",
            (chat_key, after_id),
        ).fetchall()

    def add_history(self, chat_key: str, who: str, text: str) -> None:
        """who: "user" or "ivy"."""
        with self.db:
            self.db.execute(
                "INSERT INTO history (text, who, chat_key, at) VALUES (?, ?, ?, ?)", (text, who, chat_key, time.time())
            )

    def recent_history(self, chat_key: str, limit: int) -> list[tuple[str, str]]:
        """The last `limit` (who, text) entries of one chat, oldest first."""
        rows = self.db.execute(
            "SELECT who, text FROM history WHERE chat_key = ? ORDER BY rowid DESC LIMIT ?", (chat_key, limit)
        ).fetchall()
        return [(who, text) for who, text in reversed(rows)]

    def search_history(self, match: str | None, start: float, end: float, limit: int) -> list[tuple[float, str, str]]:
        """(at, who, text) between start and end: best matches for an FTS5 `match`, or in time order without one."""
        if match:
            return self.db.execute(
                "SELECT at, who, text FROM history WHERE history MATCH ? AND at >= ? AND at < ? ORDER BY rank LIMIT ?",
                (match, start, end, limit),
            ).fetchall()
        return self.db.execute(
            "SELECT at, who, text FROM history WHERE at >= ? AND at < ? ORDER BY rowid LIMIT ?", (start, end, limit)
        ).fetchall()
