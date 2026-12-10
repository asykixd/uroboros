import asyncio
import time
from pathlib import Path
from unittest.mock import AsyncMock

import pytest

from uroboros_v2.models import MessageEvent, Reply, WorkflowSpec, preview
from uroboros_v2.runner import Runner
from uroboros_v2.store import Conflict, Store
from uroboros_v2.transport import ActionRejected, RetryAfter


@pytest.fixture
def store(tmp_path: Path) -> Store:
    store = Store(tmp_path / "workflows.sqlite3")
    store.bind_account(1)
    return store


def rule(*replies: str) -> WorkflowSpec:
    return WorkflowSpec.model_validate(
        {
            "schema_version": 1,
            "trigger": {"type": "telegram.message.received", "chat_id": 10},
            "conditions": [{"field": "text", "operator": "contains", "value": "ready"}],
            "steps": [{"type": "telegram.reply", "text": text} for text in replies],
        }
    )


def event(message_id: int = 1, **fields) -> MessageEvent:
    return MessageEvent.model_validate(
        {"account_id": 1, "chat_id": 10, "message_id": message_id, "text": "ready", **fields}
    )


def publish(store: Store, spec: WorkflowSpec) -> str:
    workflow_id = store.create_workflow("Follow up", spec)["id"]
    store.publish(workflow_id)
    return workflow_id


def claim(store: Store, now: float | None = None):
    job = store.claim(time.time() if now is None else now)
    assert job is not None
    return job


def test_preview_is_consistent_with_skipped_run(store: Store):
    spec = rule("acknowledged")
    workflow_id = publish(store, spec)
    message = event(text="waiting")
    result = preview(spec, message)
    store.enqueue(message)
    (run,) = store.list_runs(workflow_id)
    assert result == {"matched": False, "reason": "condition_1_not_matched", "steps": []}
    assert run["status"] == "skipped"
    assert run["reason"] == result["reason"]
    assert run["step"] is None


def test_draft_is_inactive_and_queue_keeps_original_version(store: Store):
    workflow_id = publish(store, rule("original", "second step"))
    store.update_draft(workflow_id, "Follow up", rule("edited"))
    store.enqueue(event())
    store.publish(workflow_id)
    store.enqueue(event())  # duplicate after publication
    store.enqueue(event(2))

    reopened = Store(store.path)
    original = claim(reopened)
    assert original.action == Reply(type="telegram.reply", text="original")
    assert original.event.text == ""  # the queue needs references, not the original text
    reopened.finish(original, "succeeded")

    edited = claim(reopened)
    assert edited.action == Reply(type="telegram.reply", text="edited")
    reopened.finish(edited, "succeeded")

    second_step = claim(reopened)
    assert second_step.run_id == original.run_id
    assert second_step.step == 1
    assert second_step.action == Reply(type="telegram.reply", text="second step")
    reopened.finish(second_step, "succeeded")
    assert reopened.claim(time.time()) is None
    assert [run["version"] for run in reopened.list_runs(workflow_id)] == [2, 1]


def test_restart_does_not_repeat_an_inflight_send(store: Store):
    workflow_id = publish(store, rule("one", "two"))
    store.enqueue(event())
    store.enqueue(event(2))
    interrupted = claim(store)

    reopened = Store(store.path)
    reopened.recover()
    waiting = claim(reopened)
    assert waiting.run_id != interrupted.run_id
    _, recovered = reopened.list_runs(workflow_id)
    assert (recovered["status"], recovered["reason"], recovered["step"]) == ("uncertain", "interrupted", 1)


def test_pause_prevents_next_step_even_if_republished_during_send(store: Store):
    workflow_id = publish(store, rule("one", "two"))
    store.enqueue(event())
    sending = claim(store)
    store.enqueue(event(2))
    store.pause(workflow_id)
    store.enqueue(event(3))
    store.publish(workflow_id)
    store.finish(sending, "succeeded")

    assert store.claim(time.time()) is None
    assert [run["status"] for run in store.list_runs(workflow_id)] == ["cancelled", "cancelled"]


def test_rejects_reuse_with_a_different_account(store: Store):
    with pytest.raises(Conflict, match="different Telegram account"):
        store.bind_account(2)
    with pytest.raises(Conflict, match="different Telegram account"):
        store.enqueue(event(account_id=2))


@pytest.mark.parametrize(
    ("failure", "status", "reason"),
    [
        (None, "succeeded", None),
        (RetryAfter(60), "queued", "flood_wait"),
        (ActionRejected("forbidden"), "failed", "forbidden"),
        (ConnectionError("private details"), "uncertain", "delivery_unknown"),
    ],
)
def test_runner_classifies_delivery(store: Store, failure, status: str, reason: str | None):
    workflow_id = publish(store, rule("acknowledged"))
    transport = AsyncMock()
    transport.execute.side_effect = failure

    async def execute() -> None:
        runner = Runner(store, transport)
        await runner.receive(event())
        job = claim(store)
        await runner._execute(job)
        transport.execute.assert_awaited_once_with(job.event, job.action)

    asyncio.run(execute())
    (run,) = store.list_runs(workflow_id)
    assert (run["status"], run["reason"], run["attempts"]) == (status, reason, 1)
    assert store.claim(time.time()) is None
    if isinstance(failure, RetryAfter):
        store.enqueue(event(2))
        reopened = Store(store.path)
        assert reopened.claim(time.time()) is None  # cooldown applies to the whole account
        retry = claim(reopened, time.time() + 61)
        assert retry.event.message_id == 2  # the other queued message is eligible again as well
        assert retry.attempt == 1
        assert claim(reopened, time.time() + 61).attempt == 2
