import asyncio
import re
from collections.abc import Awaitable, Callable
from hmac import compare_digest
from ipaddress import ip_address
from pathlib import Path
from typing import Annotated, Self

from fastapi import APIRouter, Depends, FastAPI, HTTPException, Request
from fastapi.responses import JSONResponse, Response
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, StringConstraints, model_validator
from starlette.middleware.base import RequestResponseEndpoint

from .models import Chat, ChatId, Contract, MessageEvent, MessageId, WorkflowSpec, preview
from .store import Conflict, NotFound, Store

_HOST = re.compile(r"(localhost|[0-9.]+|\[[0-9a-f:]+\])(?::[0-9]{1,5})?", re.IGNORECASE | re.ASCII)


class WorkflowBody(BaseModel):
    name: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=120)]
    spec: WorkflowSpec


class PreviewBody(BaseModel):
    spec: WorkflowSpec
    event: MessageEvent | None = None

    @model_validator(mode="after")
    def check_event(self) -> Self:
        if self.spec.trigger.type == "telegram.message.received":
            if self.event is None:
                raise ValueError("A message event is required for a Telegram message trigger")
        elif self.event is not None:
            raise ValueError("A message event is only valid for a Telegram message trigger")
        return self


class MessagePreviewBody(Contract):
    spec: WorkflowSpec
    chat_id: ChatId
    message_id: MessageId

    @model_validator(mode="after")
    def check_trigger(self) -> Self:
        if self.spec.trigger.type != "telegram.message.received":
            raise ValueError("Real message preview requires a Telegram message trigger")
        return self


def _is_loopback_host(value: str) -> bool:
    match = _HOST.fullmatch(value)
    if not match:
        return False
    host = match[1]
    if host.lower() == "localhost":
        return True
    try:
        return ip_address(host.strip("[]")).is_loopback
    except ValueError:
        return False


def create_app(
    store: Store,
    token: str,
    static_dir: Path | None = None,
    *,
    chats: Callable[[], Awaitable[list[Chat]]] | None = None,
    read_message: Callable[[int, int], Awaitable[MessageEvent | None]] | None = None,
    telegram_online: Callable[[], bool] | None = None,
) -> FastAPI:
    if not token:
        raise ValueError("An API token is required")
    expected_token = token.encode("utf-8")
    app = FastAPI(docs_url=None, redoc_url=None, openapi_url=None)

    @app.middleware("http")
    async def check_host(request: Request, call_next: RequestResponseEndpoint) -> Response:
        hosts = request.headers.getlist("host")
        if len(hosts) != 1 or not _is_loopback_host(hosts[0]):
            return JSONResponse({"detail": "A loopback Host is required"}, status_code=400)
        response = await call_next(request)
        response.headers["X-Content-Type-Options"] = "nosniff"
        response.headers["Content-Security-Policy"] = (
            "default-src 'self'; base-uri 'none'; frame-ancestors 'none'; object-src 'none'"
        )
        if request.url.path.startswith("/api/"):
            response.headers["Cache-Control"] = "no-store"
        return response

    async def authorize(request: Request) -> None:
        headers = request.headers.getlist("authorization")
        scheme, _, credentials = headers[0].partition(" ") if len(headers) == 1 else ("", "", "")
        if scheme.lower() != "bearer" or not compare_digest(credentials.strip().encode("utf-8"), expected_token):
            raise HTTPException(
                status_code=401, detail="A valid bearer token is required", headers={"WWW-Authenticate": "Bearer"}
            )

    api = APIRouter(prefix="/api", dependencies=[Depends(authorize)])

    @app.exception_handler(NotFound)
    async def not_found(request: Request, error: NotFound) -> JSONResponse:
        return JSONResponse({"detail": str(error)}, status_code=404)

    @app.exception_handler(Conflict)
    async def conflict(request: Request, error: Conflict) -> JSONResponse:
        return JSONResponse({"detail": str(error)}, status_code=409)

    @api.get("/status")
    async def status() -> dict[str, bool]:
        return {"telegram_online": telegram_online() if telegram_online else False}

    @api.get("/workflows")
    def list_workflows() -> list[dict]:
        return store.list_workflows()

    @api.post("/workflows", status_code=201)
    def create_workflow(body: WorkflowBody) -> dict:
        return store.create_workflow(body.name, body.spec)

    @api.put("/workflows/{workflow_id}")
    def update_draft(workflow_id: str, body: WorkflowBody) -> dict:
        return store.update_draft(workflow_id, body.name, body.spec)

    @api.post("/workflows/{workflow_id}/publish")
    def publish(workflow_id: str) -> dict:
        return store.publish(workflow_id)

    @api.post("/workflows/{workflow_id}/pause")
    def pause(workflow_id: str) -> dict:
        return store.pause(workflow_id)

    @api.post("/workflows/{workflow_id}/run", status_code=202)
    def run_workflow(workflow_id: str) -> dict:
        return store.enqueue_manual(workflow_id)

    @api.get("/workflows/{workflow_id}/runs")
    def list_runs(workflow_id: str) -> list[dict]:
        return store.list_runs(workflow_id)

    @api.post("/preview")
    def preview_workflow(body: PreviewBody) -> dict:
        return preview(body.spec, body.event)

    @api.post("/preview-message")
    async def preview_telegram_message(body: MessagePreviewBody) -> dict:
        if read_message is None:
            raise HTTPException(status_code=503, detail="Connect Telegram to preview a real message")
        try:
            async with asyncio.timeout(15):
                event = await read_message(body.chat_id, body.message_id)
        except Exception:
            raise HTTPException(status_code=503, detail="Telegram is temporarily unavailable") from None
        if event is None:
            raise HTTPException(status_code=404, detail="Incoming message not found in that chat")
        return preview(body.spec, event)

    @api.get("/chats")
    async def list_chats() -> list[Chat]:
        if chats is None:
            return []
        try:
            async with asyncio.timeout(15):
                return await chats()
        except Exception:
            raise HTTPException(status_code=503, detail="Telegram chats are temporarily unavailable") from None

    app.include_router(api)
    if static_dir is not None:
        app.mount("/", StaticFiles(directory=static_dir, html=True), name="ui")
    return app
