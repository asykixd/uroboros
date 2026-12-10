import asyncio
import hashlib
import os
import sys
from pathlib import Path

import pytest
from conftest import FakeMessage

from uroboros import worker_deps, worker_runtime
from uroboros.database import Database
from uroboros.errors import LoadError
from uroboros.loader import Loader
from uroboros.ratelimit import module_context

DEMO = """\
# meta runtime: isolated
# meta broker: reply
import os
from uroboros import Module, command

class WorkerDemo(Module):
    async def on_load(self):
        assert not hasattr(self, 'client')

    @command('isolated_count', aliases=['ic'], only_pm=True)
    async def counter(self, message):
        count = self.get('count', 0) + 1
        self.set('count', count)
        await message.reply(f'<b>{count}</b> pid={os.getpid()}')
"""


@pytest.fixture
def child(monkeypatch):
    async def launch(cls, image):
        proc = await asyncio.create_subprocess_exec(
            sys.executable,
            "-m",
            "uroboros.extension_worker",
            stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.DEVNULL,
            limit=worker_runtime.RESPONSE_LIMIT,
        )
        return cls(proc, [], "test")

    monkeypatch.setattr(worker_runtime.Worker, "launch", classmethod(launch))


def test_isolated_command_persists_only_its_state(tmp_path, child):
    async def scenario():
        db = Database(":memory:")
        loader = Loader(None, db, tmp_path / "modules")
        source = DEMO
        (module,) = await loader.install(source, "file:worker_demo.py")
        worker = module.worker
        command = loader.get_command("ic")
        assert command.info.only_pm and command.module is module
        msg = FakeMessage(".isolated_count")
        with module_context(module):
            await command.func(msg)
        assert len(msg.edits) == 1 and msg.edits[0].startswith("&lt;b&gt;1&lt;/b&gt; pid=")
        assert int(msg.edits[0].split("pid=")[1]) != os.getpid()
        assert worker.process.pid != os.getpid()
        await loader.unload_all()
        assert worker.process.returncode is not None

        await loader.load_all()
        module = loader.get_module("WorkerDemo")
        command = loader.get_command("isolated_count")
        with module_context(module):
            await command.func(msg)
        assert msg.edits[-1].startswith("&lt;b&gt;2&lt;/b&gt;")
        assert db.get(worker_runtime.WORKER_OWNER, module._stem) == {"count": 2}
        with pytest.raises(LoadError, match="совместимости"):
            loader.guard.set_trusted(module._stem, True)
        await loader.unload_all()
        db.close()

    asyncio.run(scenario())


def test_broker_rejects_undeclared_reply(tmp_path, child):
    async def scenario():
        db = Database(":memory:")
        loader = Loader(None, db, tmp_path / "modules")
        await loader.install(DEMO.replace("# meta broker: reply\n", ""), "file:worker_demo.py")
        message = FakeMessage(".isolated_count")
        try:
            with pytest.raises(LoadError, match="meta broker: reply"):
                await loader.get_command("isolated_count").func(message)
            assert not message.edits
        finally:
            await loader.unload_all()
            db.close()

    asyncio.run(scenario())


def test_dependency_plan_uses_only_exact_versions_and_wheel_hashes(tmp_path):
    lock = tmp_path / "requirements.lock"
    digest = "a" * 64
    lock.write_text(f"Example_Pkg==1.0 --hash=sha256:{digest}\n", "ascii")
    plan = worker_deps.plan(lock)
    assert plan.lock == f"example-pkg==1.0 --hash=sha256:{digest}\n".encode("ascii")
    assert plan.image.endswith(hashlib.sha256(plan.lock).hexdigest())
    assert "https://pypi.org/simple" in plan.describe()
    for invalid in ("example-pkg>=1", "--index-url https://example.org", "example-pkg==1", "-r unreviewed.txt"):
        lock.write_text(invalid, "ascii")
        with pytest.raises(LoadError):
            worker_deps.plan(lock)


def test_prepare_uses_approved_lock_and_an_empty_build_context(tmp_path, monkeypatch):
    lock = tmp_path / "requirements.lock"
    lock.write_text(f"example==1 --hash=sha256:{'a' * 64}\n", "ascii")
    plan = worker_deps.plan(lock)
    invoked = []
    monkeypatch.setenv("UROBOROS_BOT_TOKEN", "not-for-docker")

    def run(command, *, env, **kwargs):
        assert "UROBOROS_BOT_TOKEN" not in env
        invoked.append(command)
        if "build" in command:
            path = Path(command[-1])
            assert sorted(item.name for item in path.iterdir()) == ["Dockerfile", "requirements.lock"]
            assert (path / "requirements.lock").read_bytes() == plan.lock
            dockerfile = (path / "Dockerfile").read_text("ascii")
            assert "RUN --network=none python" in dockerfile
            assert "--only-binary=:all: --require-hashes" in dockerfile
            assert dockerfile.count("--no-deps") == 2

    monkeypatch.setattr(worker_deps.subprocess, "run", run)
    worker_deps.prepare(plan)
    assert invoked[0][-3:] == ["image", "inspect", worker_runtime.BASE_IMAGE]
    assert plan.image in invoked[1]


def test_isolated_lifecycle_failure_does_not_commit_state(tmp_path, child):
    async def scenario():
        db = Database(":memory:")
        loader = Loader(None, db, tmp_path / "modules")
        source = DEMO.replace(
            "    @command",
            "    async def on_dlmod(self):\n"
            "        self.set('count', 500)\n"
            "        raise RuntimeError('failed')\n\n"
            "    @command",
        )
        with pytest.raises(LoadError, match="RuntimeError"):
            await loader.install(source, "file:worker_demo.py")
        assert db.keys(worker_runtime.WORKER_OWNER) == []
        assert loader.get_command("isolated_count") is None
        assert not loader.installed()

    asyncio.run(scenario())


def test_failed_worker_command_does_not_commit_its_state(tmp_path, child):
    async def scenario():
        db = Database(":memory:")
        loader = Loader(None, db, tmp_path / "modules")
        source = DEMO.replace(
            "        await message.reply",
            "        if message.raw_text.endswith('fail'):\n            raise RuntimeError('failed')\n"
            "        await message.reply",
        )
        try:
            await loader.install(source, "file:worker_demo.py")
            command = loader.get_command("isolated_count")
            with pytest.raises(LoadError, match="RuntimeError"):
                await command.func(FakeMessage(".isolated_count fail"))
            message = FakeMessage(".isolated_count")
            await command.func(message)
            assert message.edits[0].startswith("&lt;b&gt;1&lt;/b&gt;")
        finally:
            await loader.unload_all()
            db.close()

    asyncio.run(scenario())


def test_worker_launch_drops_host_access_and_removes_the_container(monkeypatch):
    commands = []

    class Process:
        returncode = 0

        stdin = stdout = None

        async def wait(self):
            return 0

    async def execute(*args, **kwargs):
        commands.append(args)
        assert "UROBOROS_BOT_TOKEN" not in kwargs["env"]
        assert Path(args[2]).is_dir()
        return Process()

    monkeypatch.setenv("UROBOROS_BOT_TOKEN", "not-for-docker")
    monkeypatch.setattr(asyncio, "create_subprocess_exec", execute)

    async def scenario():
        worker = await worker_runtime.Worker.launch(worker_runtime.BASE_IMAGE)
        await worker.close()

    asyncio.run(scenario())
    run, remove = commands
    assert run[run.index("--network") + 1] == "none"
    assert run[run.index("--user") + 1] == "65534:65534"
    assert "--mount" not in run and "-v" not in run
    assert remove[-3:-1] == ("rm", "-fv") and remove[-1] == run[run.index("--name") + 1]


def test_closing_worker_finishes_in_flight_request():
    async def scenario():
        reading = asyncio.Event()

        class Output(asyncio.StreamReader):
            async def readline(self):
                reading.set()
                return await super().readline()

        class Input:
            def write(self, data):
                pass

            async def drain(self):
                pass

            def close(self):
                pass

        class Process:
            returncode = None
            stdin, stdout = Input(), Output()

            def kill(self):
                self.returncode = -9
                asyncio.get_running_loop().call_soon(self.stdout.feed_eof)

            async def wait(self):
                return self.returncode

        worker = worker_runtime.Worker(Process(), [], "test")
        request = asyncio.create_task(worker.request("command"))
        await reading.wait()
        await worker.close()
        with pytest.raises(LoadError, match="ошибки протокола"):
            await request

    asyncio.run(scenario())


@pytest.mark.skipif(os.environ.get("UROBOROS_TEST_DOCKER") != "1", reason="requires a local worker image")
def test_real_container_command_and_resource_boundary(tmp_path):
    async def scenario():
        db = Database(":memory:")
        loader = Loader(None, db, tmp_path / "modules")
        source = (
            DEMO.replace(
                "assert not hasattr(self, 'client')",
                "assert not hasattr(self, 'client')\n        assert os.getuid() == 65534\n"
                "        assert not os.path.exists('/data')\n"
                "        assert os.environ.get('UROBOROS_BOT_TOKEN') is None",
            )
            .replace("import os\n", "import os\nimport socket\n")
            .replace(
                "assert os.getuid() == 65534",
                "assert os.getuid() == 65534\n        assert {name for _, name in socket.if_nameindex()} == {'lo'}",
            )
        )
        (module,) = await loader.install(source, "file:worker_demo.py")
        try:
            message = FakeMessage(".isolated_count")
            await loader.get_command("isolated_count").func(message)
            assert message.edits[0].startswith("&lt;b&gt;1&lt;/b&gt;")
        finally:
            await loader.unload_all()
            assert module.worker.process.returncode is not None
            db.close()

    asyncio.run(scenario())
