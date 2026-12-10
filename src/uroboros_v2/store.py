import os
import sqlite3
import tempfile
import time
from collections.abc import Iterator
from contextlib import closing, contextmanager
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from uuid import uuid4

from .models import Action, DailyTrigger, MessageEvent, MessageTrigger, WorkflowSpec, match_rule
from .schedule import latest_occurrence, next_occurrence

SCHEMA_VERSION = 2
MAX_ATTEMPTS = 8
SCHEDULE_GRACE_SECONDS = 3600

_BASE_SCHEMA = (
    """
    CREATE TABLE account (
        singleton INTEGER PRIMARY KEY CHECK (singleton = 1),
        telegram_id INTEGER NOT NULL,
        retry_after REAL NOT NULL DEFAULT 0
    )
    """,
    """
    CREATE TABLE workflows (
        id INTEGER PRIMARY KEY,
        name TEXT NOT NULL,
        draft TEXT NOT NULL,
        published_version INTEGER,
        enabled INTEGER NOT NULL DEFAULT 0
    )
    """,
    """
    CREATE TABLE workflow_versions (
        workflow_id INTEGER NOT NULL REFERENCES workflows(id),
        version INTEGER NOT NULL,
        spec TEXT NOT NULL,
        PRIMARY KEY (workflow_id, version)
    )
    """,
    """
    CREATE TABLE events (
        chat_id INTEGER NOT NULL,
        message_id INTEGER NOT NULL,
        PRIMARY KEY (chat_id, message_id)
    )
    """,
)

_RUN_TABLES = (
    """
    CREATE TABLE runs (
        id INTEGER PRIMARY KEY,
        workflow_id INTEGER NOT NULL,
        version INTEGER NOT NULL,
        chat_id INTEGER,
        message_id INTEGER,
        source TEXT NOT NULL CHECK (source IN ('telegram', 'schedule', 'manual')),
        scheduled_for INTEGER,
        created_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ', 'now')),
        status TEXT NOT NULL,
        reason TEXT,
        step INTEGER NOT NULL DEFAULT 0,
        attempts INTEGER NOT NULL DEFAULT 0,
        available_at REAL NOT NULL DEFAULT 0,
        cancel_requested INTEGER NOT NULL DEFAULT 0,
        CHECK ((chat_id IS NULL) = (message_id IS NULL)),
        CHECK ((source = 'telegram') = (chat_id IS NOT NULL)),
        CHECK ((source = 'schedule') = (scheduled_for IS NOT NULL)),
        FOREIGN KEY (workflow_id, version) REFERENCES workflow_versions(workflow_id, version),
        FOREIGN KEY (chat_id, message_id) REFERENCES events(chat_id, message_id)
    )
    """,
    """
    CREATE TABLE step_attempts (
        run_id INTEGER NOT NULL REFERENCES runs(id),
        step INTEGER NOT NULL,
        attempt INTEGER NOT NULL,
        status TEXT NOT NULL,
        reason TEXT,
        PRIMARY KEY (run_id, step, attempt)
    )
    """,
)

_RUN_INDEXES = (
    "CREATE INDEX runs_ready ON runs(status, available_at, id)",
    "CREATE INDEX runs_workflow ON runs(workflow_id, id)",
    "CREATE UNIQUE INDEX runs_schedule_once ON runs(workflow_id, scheduled_for) WHERE source = 'schedule'",
)
_SCHEDULE_TABLE = """
    CREATE TABLE schedules (
        workflow_id INTEGER PRIMARY KEY,
        version INTEGER NOT NULL,
        next_run_at INTEGER NOT NULL,
        FOREIGN KEY (workflow_id, version) REFERENCES workflow_versions(workflow_id, version)
    )
"""
_SCHEDULE_INDEX = "CREATE INDEX schedules_due ON schedules(next_run_at, workflow_id)"
_WORKFLOWS = """
    SELECT workflow.*, published.spec AS published_spec, schedule.next_run_at
    FROM workflows AS workflow
    LEFT JOIN workflow_versions AS published
        ON published.workflow_id = workflow.id AND published.version = workflow.published_version
    LEFT JOIN schedules AS schedule ON schedule.workflow_id = workflow.id
"""
_RUN_FIELDS = """
    id, version, status, reason, created_at, attempts, source, scheduled_for,
    CASE WHEN status <> 'skipped' THEN step + 1 END AS step
"""


def _utc_iso(timestamp: int | None) -> str | None:
    if timestamp is None:
        return None
    return datetime.fromtimestamp(timestamp, UTC).isoformat().replace("+00:00", "Z")


def _migrate_runs(conn: sqlite3.Connection) -> None:
    conn.execute("ALTER TABLE step_attempts RENAME TO step_attempts_v1")
    conn.execute("ALTER TABLE runs RENAME TO runs_v1")
    for statement in _RUN_TABLES:
        conn.execute(statement)
    conn.execute(
        """
        INSERT INTO runs (
            id, workflow_id, version, chat_id, message_id, source, created_at, status, reason, step,
            attempts, available_at, cancel_requested
        )
        SELECT id, workflow_id, version, chat_id, message_id, 'telegram', created_at, status, reason, step,
            attempts, available_at, cancel_requested
        FROM runs_v1
        """
    )
    conn.execute(
        """
        INSERT INTO step_attempts (run_id, step, attempt, status, reason)
        SELECT run_id, step, attempt, status, reason FROM step_attempts_v1
        """
    )
    conn.execute("DROP TABLE step_attempts_v1")
    conn.execute("DROP TABLE runs_v1")


class NotFound(LookupError):
    pass


class Conflict(RuntimeError):
    pass


@dataclass(frozen=True)
class Job:
    run_id: int
    step: int
    attempt: int
    event: MessageEvent | None
    action: Action
    last_step: bool


class Store:
    def __init__(self, path: Path):
        self.path = path
        path.parent.mkdir(parents=True, exist_ok=True)
        with self._connect() as conn:
            conn.execute("PRAGMA journal_mode = WAL")
        with self._write() as conn:
            version = conn.execute("PRAGMA user_version").fetchone()[0]
            if version == 0:
                for statement in (*_BASE_SCHEMA, *_RUN_TABLES):
                    conn.execute(statement)
            elif version == 1:
                self._backup_v1()
                _migrate_runs(conn)
            elif version != SCHEMA_VERSION:
                raise Conflict(f"Unsupported database schema: {version}")
            if version < SCHEMA_VERSION:
                for statement in (*_RUN_INDEXES, _SCHEDULE_TABLE, _SCHEDULE_INDEX):
                    conn.execute(statement)
                conn.execute(f"PRAGMA user_version = {SCHEMA_VERSION}")

    def _backup_v1(self) -> None:
        # The migration holds the write lock; a separate reader can still snapshot the old WAL state.
        fd, name = tempfile.mkstemp(prefix=".pre-migration-", dir=self.path.parent)
        os.close(fd)
        temporary = Path(name)
        try:
            with self._connect() as source, closing(sqlite3.connect(temporary)) as backup:
                source.backup(backup)
            destination = self.path.with_name(f"{self.path.name}.v1.bak")
            if destination.exists() or destination.is_symlink():
                destination = self.path.with_name(f"{self.path.name}.{uuid4().hex}.v1.bak")
            temporary.replace(destination)
        finally:
            temporary.unlink(missing_ok=True)

    @contextmanager
    def _connect(self) -> Iterator[sqlite3.Connection]:
        with closing(sqlite3.connect(self.path, isolation_level=None)) as conn:
            conn.row_factory = sqlite3.Row
            conn.execute("PRAGMA foreign_keys = ON")
            conn.execute("PRAGMA synchronous = FULL")
            yield conn

    @contextmanager
    def _write(self) -> Iterator[sqlite3.Connection]:
        with self._connect() as conn, conn:
            conn.execute("BEGIN IMMEDIATE")
            yield conn

    def bind_account(self, telegram_id: int) -> None:
        with self._write() as conn:
            conn.execute("INSERT OR IGNORE INTO account (singleton, telegram_id) VALUES (1, ?)", (telegram_id,))
            bound_id = conn.execute("SELECT telegram_id FROM account").fetchone()[0]
            if bound_id != telegram_id:
                raise Conflict("This data directory belongs to a different Telegram account")

    @staticmethod
    def _workflow(conn: sqlite3.Connection, workflow_id: str) -> sqlite3.Row:
        row = conn.execute(f"{_WORKFLOWS} WHERE workflow.id = ?", (workflow_id,)).fetchone()
        if row is None:
            raise NotFound("Workflow not found")
        return row

    @staticmethod
    def _describe(row: sqlite3.Row) -> dict:
        published = row["published_spec"]
        return {
            "id": str(row["id"]),
            "name": row["name"],
            "draft": WorkflowSpec.model_validate_json(row["draft"]).model_dump(),
            "published_version": row["published_version"],
            "enabled": bool(row["enabled"]),
            "published_trigger": WorkflowSpec.model_validate_json(published).trigger.type if published else None,
            "next_run_at": _utc_iso(row["next_run_at"]),
        }

    def list_workflows(self) -> list[dict]:
        with self._connect() as conn:
            return [self._describe(row) for row in conn.execute(f"{_WORKFLOWS} ORDER BY workflow.id")]

    def get_workflow(self, workflow_id: str) -> dict:
        with self._connect() as conn:
            return self._describe(self._workflow(conn, workflow_id))

    def create_workflow(self, name: str, spec: WorkflowSpec) -> dict:
        with self._write() as conn:
            cursor = conn.execute("INSERT INTO workflows (name, draft) VALUES (?, ?)", (name, spec.model_dump_json()))
            return self._describe(self._workflow(conn, str(cursor.lastrowid)))

    def update_draft(self, workflow_id: str, name: str, spec: WorkflowSpec) -> dict:
        with self._write() as conn:
            conn.execute(
                "UPDATE workflows SET name = ?, draft = ? WHERE id = ?", (name, spec.model_dump_json(), workflow_id)
            )
            return self._describe(self._workflow(conn, workflow_id))

    def publish(self, workflow_id: str) -> dict:
        with self._write() as conn:
            row = self._workflow(conn, workflow_id)
            version = (row["published_version"] or 0) + 1
            conn.execute("INSERT INTO workflow_versions VALUES (?, ?, ?)", (row["id"], version, row["draft"]))
            conn.execute("UPDATE workflows SET published_version = ?, enabled = 1 WHERE id = ?", (version, row["id"]))
            trigger = WorkflowSpec.model_validate_json(row["draft"]).trigger
            conn.execute("DELETE FROM schedules WHERE workflow_id = ?", (row["id"],))
            if isinstance(trigger, DailyTrigger):
                next_run = next_occurrence(trigger.time, trigger.timezone, time.time())
                conn.execute("INSERT INTO schedules VALUES (?, ?, ?)", (row["id"], version, next_run))
            return self._describe(self._workflow(conn, workflow_id))

    def pause(self, workflow_id: str) -> dict:
        with self._write() as conn:
            conn.execute("UPDATE workflows SET enabled = 0 WHERE id = ?", (workflow_id,))
            conn.execute("DELETE FROM schedules WHERE workflow_id = ?", (workflow_id,))
            conn.execute(
                "UPDATE runs SET status = 'cancelled', reason = 'paused' WHERE workflow_id = ? AND status = 'queued'",
                (workflow_id,),
            )
            conn.execute(
                "UPDATE runs SET cancel_requested = 1 WHERE workflow_id = ? AND status = 'sending'", (workflow_id,)
            )
            return self._describe(self._workflow(conn, workflow_id))

    def list_runs(self, workflow_id: str, limit: int = 50) -> list[dict]:
        with self._connect() as conn:
            self._workflow(conn, workflow_id)
            rows = conn.execute(
                f"SELECT {_RUN_FIELDS} FROM runs WHERE workflow_id = ? ORDER BY id DESC LIMIT ?",
                (workflow_id, limit),
            )
            return [self._describe_run(row) for row in rows]

    @staticmethod
    def _describe_run(row: sqlite3.Row) -> dict:
        result = dict(row)
        result["scheduled_for"] = _utc_iso(result["scheduled_for"])
        return result

    def enqueue_manual(self, workflow_id: str) -> dict:
        with self._write() as conn:
            row = self._workflow(conn, workflow_id)
            if not row["enabled"]:
                raise Conflict("Publish or enable the workflow before running it")
            spec = WorkflowSpec.model_validate_json(row["published_spec"])
            if isinstance(spec.trigger, MessageTrigger):
                raise Conflict("This workflow needs an incoming Telegram message")
            if conn.execute("SELECT 1 FROM account").fetchone() is None:
                raise Conflict("Connect a Telegram account before queuing a run")
            cursor = conn.execute(
                """
                INSERT INTO runs (workflow_id, version, source, status)
                VALUES (?, ?, 'manual', 'queued')
                """,
                (row["id"], row["published_version"]),
            )
            run = conn.execute(f"SELECT {_RUN_FIELDS} FROM runs WHERE id = ?", (cursor.lastrowid,)).fetchone()
            return self._describe_run(run)

    def enqueue_due(self, now: float) -> bool:
        """Advance each due timer and record its newest occurrence in the same transaction."""
        with self._write() as conn:
            if conn.execute("SELECT 1 FROM account").fetchone() is None:
                return False
            due = conn.execute(
                """
                SELECT schedule.*, version.spec FROM schedules AS schedule
                JOIN workflow_versions AS version
                  ON version.workflow_id = schedule.workflow_id AND version.version = schedule.version
                WHERE schedule.next_run_at <= ?
                ORDER BY schedule.next_run_at, schedule.workflow_id
                """,
                (now,),
            ).fetchall()
            queued = False
            for row in due:
                trigger = WorkflowSpec.model_validate_json(row["spec"]).trigger
                if not isinstance(trigger, DailyTrigger):
                    raise Conflict("A persisted timer references a workflow without a daily trigger")
                occurrence = latest_occurrence(trigger.time, trigger.timezone, now)
                next_run = next_occurrence(trigger.time, trigger.timezone, now)
                conn.execute(
                    "UPDATE schedules SET next_run_at = ? WHERE workflow_id = ?", (next_run, row["workflow_id"])
                )
                if occurrence < row["next_run_at"]:
                    continue
                late = now - occurrence > SCHEDULE_GRACE_SECONDS
                run = conn.execute(
                    """
                    INSERT INTO runs (workflow_id, version, source, scheduled_for, status, reason)
                    VALUES (?, ?, 'schedule', ?, ?, ?)
                    ON CONFLICT(workflow_id, scheduled_for) WHERE source = 'schedule' DO NOTHING
                    """,
                    (
                        row["workflow_id"],
                        row["version"],
                        occurrence,
                        "skipped" if late else "queued",
                        "schedule_missed" if late else None,
                    ),
                )
                queued = queued or (not late and bool(run.rowcount))
            return queued

    def enqueue(self, event: MessageEvent) -> None:
        with self._write() as conn:
            account = conn.execute("SELECT telegram_id FROM account").fetchone()
            if account is None or account[0] != event.account_id:
                raise Conflict("The event belongs to a different Telegram account")
            new_event = conn.execute("INSERT OR IGNORE INTO events VALUES (?, ?)", (event.chat_id, event.message_id))
            if not new_event.rowcount:
                return
            workflows = conn.execute(
                """
                SELECT version.workflow_id, version.version, version.spec
                FROM workflows AS workflow JOIN workflow_versions AS version
                  ON version.workflow_id = workflow.id AND version.version = workflow.published_version
                WHERE workflow.enabled
                """
            )
            for row in workflows:
                spec = WorkflowSpec.model_validate_json(row["spec"])
                if not isinstance(spec.trigger, MessageTrigger):
                    continue
                reason = match_rule(spec, event)
                conn.execute(
                    """
                    INSERT INTO runs (workflow_id, version, chat_id, message_id, source, status, reason)
                    VALUES (?, ?, ?, ?, 'telegram', ?, ?)
                    """,
                    (
                        row["workflow_id"],
                        row["version"],
                        event.chat_id,
                        event.message_id,
                        "queued" if reason is None else "skipped",
                        reason,
                    ),
                )

    def recover(self) -> None:
        with self._write() as conn:
            conn.execute(
                "UPDATE step_attempts SET status = 'uncertain', reason = 'interrupted' WHERE status = 'sending'"
            )
            conn.execute("UPDATE runs SET status = 'uncertain', reason = 'interrupted' WHERE status = 'sending'")

    def claim(self, now: float) -> Job | None:
        with self._write() as conn:
            row = conn.execute(
                """
                SELECT run.*, version.spec, account.telegram_id
                FROM runs AS run
                JOIN workflow_versions AS version
                  ON version.workflow_id = run.workflow_id AND version.version = run.version
                CROSS JOIN account
                WHERE run.status = 'queued' AND run.available_at <= ? AND account.retry_after <= ?
                ORDER BY run.available_at, run.id LIMIT 1
                """,
                (now, now),
            ).fetchone()
            if row is None:
                return None
            step = row["step"]
            attempt = row["attempts"] + 1
            spec = WorkflowSpec.model_validate_json(row["spec"])
            conn.execute(
                "UPDATE runs SET status = 'sending', reason = NULL, attempts = ? WHERE id = ?", (attempt, row["id"])
            )
            conn.execute(
                "INSERT INTO step_attempts (run_id, step, attempt, status) VALUES (?, ?, ?, 'sending')",
                (row["id"], step, attempt),
            )
            event = None
            if row["source"] == "telegram":
                event = MessageEvent(
                    account_id=row["telegram_id"], chat_id=row["chat_id"], message_id=row["message_id"]
                )
            return Job(row["id"], step, attempt, event, spec.steps[step], step + 1 == len(spec.steps))

    def finish(self, job: Job, outcome: str, reason: str | None = None, *, retry_at: float | None = None) -> None:
        with self._write() as conn:
            changed = conn.execute(
                """
                UPDATE step_attempts SET status = ?, reason = ?
                WHERE run_id = ? AND step = ? AND attempt = ? AND status = 'sending'
                """,
                (outcome, reason, job.run_id, job.step, job.attempt),
            )
            if not changed.rowcount:
                raise Conflict("The step attempt is no longer in progress")
            row = conn.execute("SELECT cancel_requested FROM runs WHERE id = ?", (job.run_id,)).fetchone()
            status, step, attempts = outcome, job.step, job.attempt
            available_at = time.time()
            if outcome == "succeeded" and not job.last_step:
                status, step, attempts = "queued", step + 1, 0
            if retry_at is not None:
                conn.execute("UPDATE account SET retry_after = MAX(retry_after, ?)", (retry_at,))
                status = "failed"
                if job.attempt < MAX_ATTEMPTS:
                    status, available_at = "queued", retry_at
            if row["cancel_requested"] and status == "queued":
                status, reason = "cancelled", "paused"
            conn.execute(
                "UPDATE runs SET status = ?, reason = ?, step = ?, attempts = ?, available_at = ? WHERE id = ?",
                (status, reason, step, attempts, available_at, job.run_id),
            )
