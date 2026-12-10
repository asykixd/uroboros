import asyncio
import logging
import time

from .models import MessageEvent
from .store import Job, Store
from .transport import ActionRejected, RetryAfter, Transport

logger = logging.getLogger(__name__)


class Runner:
    def __init__(self, store: Store, transport: Transport):
        self.store = store
        self.transport = transport
        self._wake = asyncio.Event()

    async def receive(self, event: MessageEvent) -> None:
        await asyncio.to_thread(self.store.enqueue, event)
        self._wake.set()

    async def run(self) -> None:
        async with asyncio.TaskGroup() as tasks:
            tasks.create_task(self.work())
            tasks.create_task(self._tick_schedules())

    async def _tick_schedules(self) -> None:
        while True:
            if await asyncio.to_thread(self.store.enqueue_due, time.time()):
                self._wake.set()
            await asyncio.sleep(1)

    async def _execute(self, job: Job) -> None:
        try:
            async with asyncio.timeout(60):
                await self.transport.execute(job.event, job.action)
        except RetryAfter as exc:
            await asyncio.to_thread(
                self.store.finish, job, "retry", "flood_wait", retry_at=time.time() + max(exc.seconds, 1)
            )
        except ActionRejected as exc:
            await asyncio.to_thread(self.store.finish, job, "failed", str(exc))
        except Exception as exc:
            logger.warning("Telegram action outcome is unknown (%s)", type(exc).__name__)
            await asyncio.to_thread(self.store.finish, job, "uncertain", "delivery_unknown")
        else:
            await asyncio.to_thread(self.store.finish, job, "succeeded")

    async def work(self) -> None:
        while True:
            self._wake.clear()
            job = await asyncio.to_thread(self.store.claim, time.time())
            if job is not None:
                await self._execute(job)
                continue
            try:
                await asyncio.wait_for(self._wake.wait(), timeout=1)
            except TimeoutError:
                continue
