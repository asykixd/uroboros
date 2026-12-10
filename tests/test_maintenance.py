import asyncio
import json
import sqlite3
import sys
from contextlib import closing

import pytest

from uroboros import artifacts, backup, maintenance, migrations, processes, service_state
from uroboros.database import LOADER_OWNER, MAIN_OWNER, Database
from uroboros.loader import Loader


def test_doctor_reports_only_schema_and_successful_backups(tmp_path):
    db = Database(tmp_path / "uroboros.db")
    migrations.migrate(db)
    db.set("Backup", "last_auto", 123)
    db.set("Backup", "last_manual", 456)
    db.set("uroboros.inline", "token", "never-written-to-output")
    assert maintenance.doctor(tmp_path) == {
        "database": "ok",
        "schema": migrations.LATEST,
        "supported_schema": migrations.LATEST,
        "last_manual_backup": 456,
        "last_automatic_backup": 123,
    }


def test_cli_doctor_reports_missing_and_unreadable_database(tmp_path, capsys):
    assert maintenance.run(["doctor", "--json"], tmp_path) == 1
    assert json.loads(capsys.readouterr().out)["database"] == "missing"
    (tmp_path / "uroboros.db").write_bytes(b"invalid sqlite")
    assert maintenance.run(["doctor", "--json"], tmp_path) == 1
    assert json.loads(capsys.readouterr().out)["database"] == "unreadable"


def test_doctor_ignores_invalid_backup_metadata(tmp_path):
    path = tmp_path / "uroboros.db"
    db = Database(path)
    migrations.migrate(db)
    db.set("Backup", "last_auto", 123)
    db.close()
    with closing(sqlite3.connect(path)) as conn, conn:
        conn.execute("INSERT INTO kv VALUES ('Backup', 'last_manual', 'invalid JSON')")
    result = maintenance.doctor(tmp_path)
    assert result["database"] == "ok" and result["schema"] == migrations.LATEST
    assert result["last_automatic_backup"] == 123 and result["last_manual_backup"] is None


def test_module_plan_does_not_execute_source(tmp_path):
    db = Database(tmp_path / "uroboros.db")
    loader = Loader(None, db, tmp_path / "modules")
    source = "# meta permissions: none\nfrom uroboros import Module\nclass Local(Module):\n    pass\n"
    asyncio.run(loader.install(source, "https://example.com/module.py?private=1"))
    plan_path = tmp_path / "plan.py"
    plan_path.write_text(
        source.replace("permissions: none", "permissions: network") + "raise RuntimeError('must only parse')\n",
        "utf-8",
    )
    plan, ok = maintenance.modules(tmp_path, plan_path, "local")
    assert ok and plan["requires_approval"] and plan["permissions_delta"] == {"added": ["network"], "removed": []}
    records, ok = maintenance.modules(tmp_path)
    assert ok and records[0]["source"] == "https://example.com/module.py"
    (loader.modules_dir / "local.py").write_bytes(plan_path.read_bytes())
    assert not maintenance.modules(tmp_path)[1]


def test_module_verify_finds_unregistered_and_unreadable_sources(tmp_path):
    directory = tmp_path / "modules"
    directory.mkdir()
    db = Database(tmp_path / "uroboros.db")
    db.set(LOADER_OWNER, "installed", {"broken": "file:broken.py"})
    db.close()
    (directory / "broken.py").write_bytes(b"\xff")
    (directory / "unregistered.py").write_text("raise RuntimeError('never execute')", "utf-8")
    records, ok = maintenance.modules(tmp_path)
    assert not ok
    assert [row["status"] for row in records] == ["unreadable", "unregistered"]


def test_local_restore_previews_and_checks_archive_digest(tmp_path, capsys):
    path = tmp_path / "uroboros.db"
    db = Database(path)
    db.set(MAIN_OWNER, "prefix", ".")
    external = Database(":memory:")
    external.set("Sample", "flag", "new value")
    file = tmp_path / "backup.zip"
    file.write_bytes(backup.create(external, tmp_path / "foreign"))
    db.close()

    assert maintenance.run(["backup", "restore", str(file)], tmp_path) == 0
    plan = json.loads(capsys.readouterr().out)
    assert plan["settings_added"] == 1 and not (tmp_path / ".service" / "restore-previous.urb").exists()
    assert maintenance.run(["backup", "verify", str(file)], tmp_path) == 0
    assert json.loads(capsys.readouterr().out)["sha256"] == plan["sha256"]
    with pytest.raises(SystemExit) as exit_info:
        maintenance.run(["backup", "restore", str(file), "--apply", "--sha256", "wrong"], tmp_path)
    assert exit_info.value.code == 1
    assert maintenance.run(["backup", "restore", str(file), "--apply", "--sha256", plan["sha256"]], tmp_path) == 0
    assert (tmp_path / ".service" / "restore-previous.urb").is_file()
    db = Database(path)
    assert db.get(MAIN_OWNER, "prefix") == "." and db.get("Sample", "flag") == "new value"


def test_subprocess_output_and_time_are_bounded():
    code, output = asyncio.run(processes.run((sys.executable, "-c", "print('x' * 65536)"), timeout=5, limit=128))
    assert code == 1 and output.splitlines() == ["x" * 128, "Превышен лимит вывода"]
    code, output = asyncio.run(
        processes.run((sys.executable, "-c", "import time; time.sleep(60)"), timeout=0.5, limit=128)
    )
    assert code == 1 and output == "Истёк срок выполнения"


def test_subprocess_reads_stdin_and_combines_output():
    code = "import sys; print(sys.stdin.read(), flush=True); print('stderr', file=sys.stderr)"
    result = asyncio.run(processes.run((sys.executable, "-c", code), timeout=5, limit=128, input_data=b"stdin"))
    assert result[0] == 0 and result[1].splitlines() == ["stdin", "stderr"]


def test_cancelled_subprocess_is_reaped(monkeypatch):
    async def scenario():
        started = asyncio.Event()
        loop = asyncio.get_running_loop()
        spawn = loop.subprocess_exec
        process = None

        async def capture(factory, *command, **kwargs):
            nonlocal process
            child, protocol = await spawn(factory, *command, **kwargs)
            if command[0] == sys.executable:
                process = child
                started.set()
            return child, protocol

        monkeypatch.setattr(loop, "subprocess_exec", capture)
        task = asyncio.create_task(
            processes.run((sys.executable, "-c", "import time; time.sleep(60)"), timeout=15, limit=128)
        )
        await asyncio.wait_for(started.wait(), 5)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        assert process is not None and process.get_returncode() is not None

    asyncio.run(scenario())


@pytest.mark.skipif(sys.platform != "win32", reason="Windows can leave inherited pipes open after the parent exits")
@pytest.mark.parametrize("wait_for_deadline", [False, True])
def test_subprocess_windows_job_stops_descendants(tmp_path, caplog, wait_for_deadline):
    async def scenario():
        release = tmp_path / "release"
        ready = tmp_path / "ready"
        late = tmp_path / "late"
        child = (
            "import time\n"
            "from pathlib import Path\n"
            f"release = Path({str(release)!r})\n"
            "print('child ready', flush=True)\n"
            f"Path({str(ready)!r}).touch()\n"
            "deadline = time.monotonic() + 10\n"
            "while not release.exists() and time.monotonic() < deadline:\n"
            "    time.sleep(0.05)\n"
            "if release.exists():\n"
            f"    Path({str(late)!r}).touch()\n"
        )
        intermediate = f"import subprocess, sys; subprocess.Popen([sys.executable, '-c', {child!r}])"
        parent = (
            "import subprocess, sys, time\n"
            "from pathlib import Path\n"
            f"subprocess.run([sys.executable, '-c', {intermediate!r}], check=True)\n"
            f"ready = Path({str(ready)!r})\n"
            "deadline = time.monotonic() + 5\n"
            "while not ready.exists() and time.monotonic() < deadline:\n"
            "    time.sleep(0.02)\n"
            "assert ready.exists()\n"
            "print('intermediate exited', flush=True)\n"
        )
        if wait_for_deadline:
            parent += "time.sleep(10)\n"
        try:
            code, output = await processes.run((sys.executable, "-c", parent), timeout=4, limit=128)
            assert ready.exists()
            fallback = next((r.message for r in caplog.records if "Job Object unavailable" in r.message), None)
            if fallback:
                pytest.skip(fallback)
            assert "intermediate exited" in output and "child ready" in output
            assert code == int(wait_for_deadline)
            assert output.endswith("Истёк срок выполнения") == wait_for_deadline
        finally:
            release.touch()
        await asyncio.sleep(0.6)
        assert not late.exists()

    asyncio.run(scenario())


@pytest.mark.skipif(sys.platform != "win32", reason="Windows launcher only")
def test_subprocess_windows_job_denial_keeps_output_and_exit_code(tmp_path, monkeypatch, caplog):
    shim = tmp_path / "denied.py"
    shim.write_text(
        "import runpy, sys\n"
        f"main = runpy.run_path({str(processes._WINDOWS_LAUNCHER)!r})['main']\n"
        "main.__globals__['_assign_job'] = lambda: ('AssignProcessToJobObject', 5)\n"
        "sys.exit(main(sys.argv[1:]))\n",
        "utf-8",
    )
    monkeypatch.setattr(processes, "_WINDOWS_LAUNCHER", shim)
    overflowing = (sys.executable, "-c", "import time; print('overflow', flush=True); time.sleep(10)")
    assert asyncio.run(processes.run(overflowing, timeout=5, limit=2)) == (1, "ov\nПревышен лимит вывода")
    command = (sys.executable, "-c", "print('ok'); raise SystemExit(7)")
    assert asyncio.run(processes.run(command, timeout=5, limit=128)) == (7, "ok")
    assert "AssignProcessToJobObject:5" in caplog.text and "uses taskkill" in caplog.text


@pytest.mark.parametrize("committed", [False, True])
def test_recover_split_file_and_metadata_publication(tmp_path, committed):
    db = Database(tmp_path / "uroboros.db")
    directory = tmp_path / "modules"
    directory.mkdir()
    previous = directory / "previous.py"
    added = directory / "added.py"
    previous.write_bytes(b"updated")
    added.write_bytes(b"new")
    root = artifacts._journal(directory)
    root.mkdir(parents=True)
    (root / "old-0").write_bytes(b"previous")
    payload = json.dumps(["abc", "modules", [["module", "previous", True], ["module", "added", False]]])
    signature = service_state.sign(tmp_path, artifacts._PURPOSE, payload.encode("ascii"))
    (root / "journal.json").write_text(json.dumps([payload, signature]), "ascii")
    if committed:
        db.set(LOADER_OWNER, artifacts._CHANGE_KEY, "abc")

    artifacts.recover(directory, db)
    assert previous.read_bytes() == (b"updated" if committed else b"previous")
    assert added.exists() == committed
    assert not root.exists()
