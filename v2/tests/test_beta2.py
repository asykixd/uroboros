import asyncio
import sqlite3
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing, suppress
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace

import pytest

from uroboros_v2 import runner as runner_module
from uroboros_v2 import store as store_module
from uroboros_v2.models import MessageEvent, Send, WorkflowSpec
from uroboros_v2.runner import Runner
from uroboros_v2.store import Store

PUBLISHED_AT = datetime(2026, 12, 10, 9, 0, tzinfo=UTC).timestamp()
DUE_AT = datetime(2026, 12, 10, 10, 0, tzinfo=UTC).timestamp()
DAY = 86400

_BETA1_SCHEMA = """
CREATE TABLE account (singleton INTEGER PRIMARY KEY, telegram_id INTEGER NOT NULL, retry_after REAL NOT NULL DEFAULT 0);
CREATE TABLE workflows (id INTEGER PRIMARY KEY, name TEXT NOT NULL, draft TEXT NOT NULL, published_version INTEGER,
                        enabled INTEGER NOT NULL DEFAULT 0);
CREATE TABLE workflow_versions (workflow_id INTEGER NOT NULL REFERENCES workflows(id), version INTEGER NOT NULL,
                                spec TEXT NOT NULL, PRIMARY KEY (workflow_id, version));
CREATE TABLE events (chat_id INTEGER NOT NULL, message_id INTEGER NOT NULL, PRIMARY KEY (chat_id, message_id));
CREATE TABLE runs (
    id INTEGER PRIMARY KEY,
    workflow_id INTEGER NOT NULL,
    version INTEGER NOT NULL,
    chat_id INTEGER NOT NULL,
    message_id INTEGER NOT NULL,
    created_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ', 'now')),
    status TEXT NOT NULL,
    reason TEXT,
    step INTEGER NOT NULL DEFAULT 0,
    attempts INTEGER NOT NULL DEFAULT 0,
    available_at REAL NOT NULL DEFAULT 0,
    cancel_requested INTEGER NOT NULL DEFAULT 0,
    FOREIGN KEY (workflow_id, version) REFERENCES workflow_versions(workflow_id, version),
    FOREIGN KEY (chat_id, message_id) REFERENCES events(chat_id, message_id)
);
CREATE INDEX runs_ready ON runs(status, available_at, id);
CREATE INDEX runs_workflow ON runs(workflow_id, id);
CREATE TABLE step_attempts (
    run_id INTEGER NOT NULL REFERENCES runs(id),
    step INTEGER NOT NULL,
    attempt INTEGER NOT NULL,
    status TEXT NOT NULL,
    reason TEXT,
    PRIMARY KEY (run_id, step, attempt)
);
PRAGMA user_version = 1;
"""


def specification(trigger: dict, text: str = "Update") -> WorkflowSpec:
    return WorkflowSpec.model_validate(
        {
            "schema_version": 1,
            "trigger": trigger,
            "steps": [{"type": "telegram.send", "chat_id": 10, "text": text}],
        }
    )


def daily(text: str = "Update", *, clock: str = "10:00") -> WorkflowSpec:
    return specification({"type": "schedule.daily", "time": clock, "timezone": "UTC"}, text)


@pytest.fixture
def store(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Store:
    monkeypatch.setattr(store_module, "time", SimpleNamespace(time=lambda: PUBLISHED_AT))
    store = Store(tmp_path / "workflows.sqlite3")
    store.bind_account(1)
    return store


def test_beta1_upgrade_preserves_drafts_queue_and_step_history(tmp_path: Path):
    path = tmp_path / "workflows.sqlite3"
    previous_spec = specification({"type": "telegram.message.received", "chat_id": 20}, "published").model_dump_json()
    draft = specification({"type": "telegram.message.received", "chat_id": 20}, "draft").model_dump_json()
    with closing(sqlite3.connect(path)) as old, old:
        old.executescript(_BETA1_SCHEMA)
        old.execute("INSERT INTO account (singleton, telegram_id) VALUES (1, 1)")
        old.execute("INSERT INTO workflows VALUES (1, 'Existing workflow', ?, 1, 1)", (draft,))
        old.execute("INSERT INTO workflow_versions VALUES (1, 1, ?)", (previous_spec,))
        old.execute("INSERT INTO events VALUES (20, 1), (20, 2)")
        old.execute(
            """
            INSERT INTO runs (id, workflow_id, version, chat_id, message_id, status, attempts)
            VALUES (10, 1, 1, 20, 1, 'sending', 1), (11, 1, 1, 20, 2, 'queued', 0)
            """
        )
        old.execute("INSERT INTO step_attempts VALUES (10, 0, 1, 'sending', NULL)")

    updated = Store(path)
    with closing(sqlite3.connect(tmp_path / f"{path.name}.v1.bak")) as backup:
        assert backup.execute("PRAGMA user_version").fetchone() == (1,)
        assert backup.execute("SELECT id, status FROM runs ORDER BY id").fetchall() == [(10, "sending"), (11, "queued")]
    assert updated.get_workflow("1")["draft"]["steps"][0]["text"] == "draft"
    assert updated.get_workflow("1")["published_trigger"] == "telegram.message.received"

    updated.recover()
    job = updated.claim(DUE_AT)
    assert job is not None
    assert job.event == MessageEvent(account_id=1, chat_id=20, message_id=2)
    assert job.action == Send(type="telegram.send", chat_id=10, text="published")
    updated.finish(job, "succeeded")
    # The migration preserved the original deduplication keys.
    updated.enqueue(MessageEvent(account_id=1, chat_id=20, message_id=2))
    runs = Store(path).list_runs("1")
    assert [(run["id"], run["source"], run["status"]) for run in runs] == [
        (11, "telegram", "succeeded"),
        (10, "telegram", "uncertain"),
    ]
    with closing(sqlite3.connect(path)) as upgraded:
        assert upgraded.execute("PRAGMA foreign_key_check").fetchall() == []
        assert upgraded.execute("SELECT status FROM step_attempts WHERE run_id = 10").fetchone() == ("uncertain",)


def test_schedule_uses_published_version_and_accepts_one_claim_across_restart(store: Store):
    workflow_id = store.create_workflow("Daily", daily())["id"]
    published = store.publish(workflow_id)
    assert published["next_run_at"] == "2026-12-10T10:00:00Z"
    store.update_draft(workflow_id, "New draft", daily("Edited", clock="11:00"))
    assert store.enqueue_due(DUE_AT - 0.1) is False
    with ThreadPoolExecutor(max_workers=2) as threads:
        assert sorted(threads.map(store.enqueue_due, (DUE_AT, DUE_AT))) == [False, True]

    reopened = Store(store.path)
    assert reopened.get_workflow(workflow_id)["next_run_at"] == "2026-12-11T10:00:00Z"
    (run,) = reopened.list_runs(workflow_id)
    assert (run["source"], run["scheduled_for"], run["status"]) == ("schedule", "2026-12-10T10:00:00Z", "queued")
    job = reopened.claim(DUE_AT)
    assert job is not None and job.event is None
    assert job.action == Send(type="telegram.send", chat_id=10, text="Update")
    reopened.finish(job, "succeeded")

    # Publishing again after the clock goes backward does not deliver the old occurrence.
    store.update_draft(workflow_id, "Another version", daily())
    store.publish(workflow_id)
    assert reopened.enqueue_due(DUE_AT) is False
    assert len(reopened.list_runs(workflow_id)) == 1


def test_missed_schedule_and_pause(store: Store):
    workflow_id = store.create_workflow("Daily", daily())["id"]
    store.publish(workflow_id)
    assert store.enqueue_due(DUE_AT + 2 * DAY + 3601) is False
    (run,) = store.list_runs(workflow_id)
    assert (run["status"], run["reason"], run["scheduled_for"]) == (
        "skipped",
        "schedule_missed",
        "2026-12-12T10:00:00Z",
    )
    assert store.claim(DUE_AT + 2 * DAY + 3601) is None
    assert store.enqueue_due(DUE_AT + 3 * DAY + 3600) is True
    store.pause(workflow_id)
    assert store.get_workflow(workflow_id)["next_run_at"] is None
    assert store.enqueue_due(DUE_AT + 4 * DAY) is False
    assert [run["status"] for run in store.list_runs(workflow_id)] == ["cancelled", "skipped"]


def test_incoming_messages_do_not_run_non_message_workflows(store: Store):
    ids = [store.create_workflow("Rule", spec)["id"] for spec in (daily(), specification({"type": "manual"}))]
    for workflow_id in ids:
        store.publish(workflow_id)
    store.enqueue(MessageEvent(account_id=1, chat_id=20, message_id=1))
    assert [store.list_runs(workflow_id) for workflow_id in ids] == [[], []]


def test_scheduler_runs_a_due_action_without_message_context(store: Store, monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setattr(runner_module, "time", SimpleNamespace(time=lambda: DUE_AT + 1))
    workflow_id = store.create_workflow("Daily", daily())["id"]
    store.publish(workflow_id)
    deliveries = []

    async def execute(event: MessageEvent | None, action: Send) -> None:
        deliveries.append((event, action))

    async def scenario() -> None:
        runner = Runner(store, SimpleNamespace(execute=execute))
        task = asyncio.create_task(runner.run())
        try:
            async with asyncio.timeout(5):
                while True:
                    runs = await asyncio.to_thread(store.list_runs, workflow_id)
                    if runs and runs[0]["status"] == "succeeded":
                        break
                    await asyncio.sleep(0.01)
        finally:
            task.cancel()
            with suppress(asyncio.CancelledError):
                await task

    asyncio.run(scenario())
    assert deliveries == [(None, Send(type="telegram.send", chat_id=10, text="Update"))]
