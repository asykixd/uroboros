import asyncio
import json
import sys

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
