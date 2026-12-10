from collections.abc import Iterator
from datetime import UTC, datetime
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from uroboros_v2.api import create_app
from uroboros_v2.models import Chat, MessageEvent
from uroboros_v2.store import Conflict, Store

TOKEN = "offline-test-token"
AUTH = {"Authorization": f"Bearer {TOKEN}"}


@pytest.fixture
def store(tmp_path: Path) -> Store:
    return Store(tmp_path / "workflows.sqlite3")


@pytest.fixture
def client(store: Store) -> Iterator[TestClient]:
    with TestClient(create_app(store, TOKEN), base_url="http://127.0.0.1:8000") as client:
        yield client


@pytest.fixture
def spec() -> dict:
    return {
        "schema_version": 1,
        "trigger": {"type": "telegram.message.received", "chat_id": -123},
        "conditions": [{"field": "attachment.extension", "operator": "equals", "value": "pdf"}],
        "steps": [{"type": "telegram.forward", "chat_id": -456}],
    }


@pytest.fixture(
    params=[
        pytest.param({"type": "manual"}, id="manual"),
        pytest.param({"type": "schedule.daily", "time": "09:00", "timezone": "UTC"}, id="daily"),
    ]
)
def non_message_spec(request: pytest.FixtureRequest) -> dict:
    return {
        "schema_version": 1,
        "trigger": request.param,
        "conditions": [],
        "steps": [{"type": "telegram.send", "chat_id": -456, "text": "Reminder"}],
    }


@pytest.mark.parametrize(
    ("method", "path"),
    [
        ("GET", "/api/workflows"),
        ("GET", "/api/chats"),
        ("GET", "/api/status"),
        ("POST", "/api/workflows"),
        ("PUT", "/api/workflows/unknown"),
        ("POST", "/api/workflows/unknown/publish"),
        ("POST", "/api/workflows/unknown/pause"),
        ("POST", "/api/workflows/unknown/run"),
        ("GET", "/api/workflows/unknown/runs"),
        ("POST", "/api/preview"),
        ("POST", "/api/preview-message"),
    ],
)
def test_api_routes_require_bearer_auth(client: TestClient, method: str, path: str):
    response = client.request(method, path)
    assert response.status_code == 401
    assert response.headers["WWW-Authenticate"] == "Bearer"


@pytest.mark.parametrize("authorization", ["Bearer wrong", f"Basic {TOKEN}"])
def test_api_rejects_bad_credentials(client: TestClient, authorization: str):
    response = client.get("/api/workflows", headers={"Authorization": authorization})
    assert response.status_code == 401
    assert authorization not in response.text


@pytest.mark.parametrize("host", ["localhost:8000", "[::1]:8000", "127.0.0.2:8000"])
def test_api_accepts_loopback_host(client: TestClient, host: str):
    assert client.get("/api/workflows", headers={**AUTH, "Host": host}).status_code == 200


@pytest.mark.parametrize("host", ["example.org", "localhost.example.org", "192.168.1.1", "[2001:db8::1]", ""])
def test_api_rejects_non_loopback_host(client: TestClient, host: str):
    assert client.get("/api/workflows", headers={**AUTH, "Host": host}).status_code == 400


def test_workflow_lifecycle(client: TestClient, store: Store, spec: dict):
    assert client.get("/api/workflows", headers=AUTH).json() == []

    created = client.post("/api/workflows", headers=AUTH, json={"name": "Forward invoices", "spec": spec})
    assert created.status_code == 201
    workflow = created.json()
    workflow_id = workflow["id"]
    path = f"/api/workflows/{workflow_id}"
    assert workflow == {
        "id": workflow_id,
        "name": "Forward invoices",
        "draft": spec,
        "published_version": None,
        "published_trigger": None,
        "enabled": False,
        "next_run_at": None,
    }

    published = client.post(f"{path}/publish", headers=AUTH)
    assert published.status_code == 200
    assert published.json() == {
        **workflow,
        "published_version": 1,
        "published_trigger": "telegram.message.received",
        "enabled": True,
    }

    edited_spec = {**spec, "steps": [{"type": "telegram.reply", "text": "Received"}]}
    edited = client.put(path, headers=AUTH, json={"name": "Confirm invoices", "spec": edited_spec})
    assert edited.status_code == 200
    assert edited.json() == {**published.json(), "name": "Confirm invoices", "draft": edited_spec}

    republished = client.post(f"{path}/publish", headers=AUTH)
    assert republished.status_code == 200
    assert republished.json() == {**edited.json(), "published_version": 2}

    store.bind_account(1)
    store.enqueue(MessageEvent(account_id=1, chat_id=-123, message_id=42, attachment_extension="pdf"))

    paused = client.post(f"{path}/pause", headers=AUTH)
    assert paused.status_code == 200
    assert paused.json() == {**republished.json(), "enabled": False}
    assert client.get("/api/workflows", headers=AUTH).json() == [paused.json()]

    runs = client.get(f"{path}/runs", headers=AUTH)
    assert runs.status_code == 200
    (run,) = runs.json()
    assert run == {
        "id": 1,
        "version": 2,
        "status": "cancelled",
        "reason": "paused",
        "created_at": run["created_at"],
        "step": 1,
        "attempts": 0,
        "source": "telegram",
        "scheduled_for": None,
    }
    assert isinstance(run["created_at"], str)


def test_manual_run_uses_published_version(client: TestClient, store: Store, spec: dict, non_message_spec: dict):
    created = client.post("/api/workflows", headers=AUTH, json={"name": "Reminder", "spec": non_message_spec})
    assert created.status_code == 201
    path = f"/api/workflows/{created.json()['id']}"
    assert client.post(f"{path}/run", headers=AUTH).status_code == 409

    published = client.post(f"{path}/publish", headers=AUTH)
    assert published.status_code == 200
    trigger = non_message_spec["trigger"]["type"]
    assert published.json()["published_trigger"] == trigger
    next_run_at = published.json()["next_run_at"]
    if trigger == "schedule.daily":
        next_run = datetime.fromisoformat(next_run_at)
        assert next_run.tzinfo == UTC
        assert next_run.hour == 9 and next_run.minute == 0
    else:
        assert next_run_at is None
    assert client.post(f"{path}/run", headers=AUTH).status_code == 409

    store.bind_account(1)
    edited = client.put(path, headers=AUTH, json={"name": "Reminder", "spec": spec})
    assert edited.status_code == 200
    assert edited.json()["published_trigger"] == trigger
    assert edited.json()["next_run_at"] == next_run_at

    queued = client.post(f"{path}/run", headers=AUTH)
    assert queued.status_code == 202
    run = queued.json()
    assert run == {
        "id": run["id"],
        "version": 1,
        "status": "queued",
        "reason": None,
        "created_at": run["created_at"],
        "step": 1,
        "attempts": 0,
        "source": "manual",
        "scheduled_for": None,
    }
    assert isinstance(run["id"], int)
    assert isinstance(run["created_at"], str)
    assert client.get(f"{path}/runs", headers=AUTH).json() == [run]

    paused = client.post(f"{path}/pause", headers=AUTH)
    assert paused.status_code == 200
    assert paused.json()["published_trigger"] == trigger
    assert paused.json()["next_run_at"] is None
    assert client.post(f"{path}/run", headers=AUTH).status_code == 409
    assert client.get(f"{path}/runs", headers=AUTH).json() == [{**run, "status": "cancelled", "reason": "paused"}]

    assert client.post(f"{path}/publish", headers=AUTH).status_code == 200
    assert client.post(f"{path}/run", headers=AUTH).status_code == 409


def test_scheduled_run_is_listed_with_its_occurrence(client: TestClient, store: Store):
    store.bind_account(1)
    spec = {
        "schema_version": 1,
        "trigger": {"type": "schedule.daily", "time": "09:00", "timezone": "America/New_York"},
        "steps": [{"type": "telegram.send", "chat_id": -456, "text": "Reminder"}],
    }
    created = client.post("/api/workflows", headers=AUTH, json={"name": "Daily reminder", "spec": spec})
    assert created.status_code == 201
    path = f"/api/workflows/{created.json()['id']}"
    published = client.post(f"{path}/publish", headers=AUTH)
    assert published.status_code == 200
    occurrence = datetime.fromisoformat(published.json()["next_run_at"])
    assert occurrence.tzinfo == UTC
    assert store.enqueue_due(occurrence.timestamp())

    runs = client.get(f"{path}/runs", headers=AUTH)
    assert runs.status_code == 200
    (run,) = runs.json()
    assert run["source"] == "schedule"
    assert run["status"] == "queued"
    assert datetime.fromisoformat(run["scheduled_for"]) == occurrence
    (workflow,) = client.get("/api/workflows", headers=AUTH).json()
    assert datetime.fromisoformat(workflow["next_run_at"]) > occurrence


def test_workflow_not_found_and_conflict(client: TestClient, store: Store, monkeypatch: pytest.MonkeyPatch):
    assert client.get("/api/workflows/unknown/runs", headers=AUTH).status_code == 404
    assert client.post("/api/workflows/unknown/run", headers=AUTH).status_code == 404

    def reject_publish(workflow_id: str) -> dict:
        raise Conflict("Cannot publish workflow")

    monkeypatch.setattr(store, "publish", reject_publish)
    response = client.post("/api/workflows/unknown/publish", headers=AUTH)
    assert response.status_code == 409
    assert response.json() == {"detail": "Cannot publish workflow"}


def test_preview_is_read_only_and_validates_input(client: TestClient, spec: dict):
    event = {
        "account_id": 1,
        "chat_id": -123,
        "message_id": 42,
        "sender_id": 7,
        "text": "Invoice",
        "attachment_extension": "pdf",
    }
    matched = client.post("/api/preview", headers=AUTH, json={"spec": spec, "event": event})
    assert matched.status_code == 200
    assert matched.json() == {"matched": True, "reason": None, "steps": spec["steps"]}

    unmatched = client.post("/api/preview", headers=AUTH, json={"spec": spec, "event": {**event, "chat_id": -10}})
    assert unmatched.status_code == 200
    assert unmatched.json() == {"matched": False, "reason": "chat_mismatch", "steps": []}

    invalid = client.post("/api/preview", headers=AUTH, json={"spec": spec, "event": {**event, "message_id": "42"}})
    assert invalid.status_code == 422
    assert client.post("/api/preview", headers=AUTH, json={"spec": spec}).status_code == 422
    assert client.post("/api/preview", headers=AUTH, json={"spec": spec, "event": None}).status_code == 422
    assert client.get("/api/workflows", headers=AUTH).json() == []


def test_non_message_preview_is_read_only(client: TestClient, non_message_spec: dict):
    for fields in ({}, {"event": None}):
        result = client.post("/api/preview", headers=AUTH, json={"spec": non_message_spec, **fields})
        assert result.status_code == 200
        assert result.json() == {"matched": True, "reason": None, "steps": non_message_spec["steps"]}

    event = {"account_id": 1, "chat_id": -123, "message_id": 42}
    rejected = client.post("/api/preview", headers=AUTH, json={"spec": non_message_spec, "event": event})
    assert rejected.status_code == 422
    assert client.get("/api/workflows", headers=AUTH).json() == []


def test_real_message_preview_rejects_non_message_before_transport(store: Store, non_message_spec: dict):
    calls = []

    async def read_message(chat_id: int, message_id: int) -> MessageEvent | None:
        calls.append((chat_id, message_id))
        return None

    with TestClient(create_app(store, TOKEN, read_message=read_message), base_url="http://localhost:8000") as online:
        body = {"spec": non_message_spec, "chat_id": -123, "message_id": 42}
        assert online.post("/api/preview-message", headers=AUTH, json=body).status_code == 422
    assert calls == []


def test_optional_vite_ui(store: Store, tmp_path: Path):
    dist = tmp_path / "dist"
    assets = dist / "assets"
    assets.mkdir(parents=True)
    page = '<script type="module" src="/assets/app.js"></script>'
    (dist / "index.html").write_text(page, encoding="utf-8")
    (assets / "app.js").write_text("export {};", encoding="utf-8")

    with TestClient(create_app(store, TOKEN, dist), base_url="http://localhost:8000") as client:
        assert client.get("/").text == page
        assert client.get("/assets/app.js").text == "export {};"
        assert client.get("/", headers={"Host": "example.org"}).status_code == 400
        assert client.get("/api/workflows", headers=AUTH).json() == []
        for path in ("/api/unknown", "/docs", "/redoc", "/openapi.json"):
            assert client.get(path).status_code == 404


def test_chat_catalog_uses_the_connected_transport(client: TestClient, store: Store):
    assert client.get("/api/chats", headers=AUTH).json() == []
    assert client.get("/api/status", headers=AUTH).json() == {"telegram_online": False}

    async def chats() -> list[Chat]:
        return [Chat(id=-100123456789, title="Team")]

    app = create_app(store, TOKEN, chats=chats, telegram_online=lambda: True)
    with TestClient(app, base_url="http://localhost:8000") as online:
        assert online.get("/api/chats", headers=AUTH).json() == [{"id": -100123456789, "title": "Team"}]
        assert online.get("/api/status", headers=AUTH).json() == {"telegram_online": True}


def test_real_message_preview_only_reads_from_telegram(client: TestClient, store: Store, spec: dict):
    body = {"spec": spec, "chat_id": -123, "message_id": 42}
    assert client.post("/api/preview-message", headers=AUTH, json=body).status_code == 503

    async def read_message(chat_id: int, message_id: int) -> MessageEvent | None:
        if chat_id == -123 and message_id == 42:
            return MessageEvent(account_id=1, chat_id=chat_id, message_id=message_id, attachment_extension="pdf")
        return None

    with TestClient(create_app(store, TOKEN, read_message=read_message), base_url="http://localhost:8000") as online:
        result = online.post("/api/preview-message", headers=AUTH, json=body)
        assert result.json() == {"matched": True, "reason": None, "steps": spec["steps"]}
        missing = online.post("/api/preview-message", headers=AUTH, json={**body, "message_id": 43})
        assert missing.status_code == 404
        assert store.list_workflows() == []
