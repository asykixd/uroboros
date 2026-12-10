import asyncio
import hashlib
import json
import sys

import pytest
from conftest import FakeMessage

from uroboros import healthcheck, main, service_state, updater, utils
from uroboros.database import MAIN_OWNER, Database

SHA = "a" * 40


@pytest.fixture
def ran(monkeypatch):
    calls = []

    def fake_run(step):
        calls.append(step)
        return 0, ""

    monkeypatch.setattr(healthcheck, "_run", fake_run)
    return calls


def test_confirm_keeps_new_version(tmp_path):
    healthcheck.arm(tmp_path, updater.Rollback("git", SHA), "1.0.0", "origin/dev")
    pending = healthcheck.begin(tmp_path)
    assert pending.attempts == 1 and pending.previous == "1.0.0" and pending.rollback.ref == SHA
    healthcheck.confirm(tmp_path, healthy=True)
    assert not healthcheck.is_pending(tmp_path) and healthcheck.begin(tmp_path) is None


def test_rollback_restores_pre_migration_database(tmp_path, ran):
    path = tmp_path / "uroboros.db"
    db = Database(path)
    db.set(MAIN_OWNER, "schema", 1)
    db.set(MAIN_OWNER, "prefix", "!")
    healthcheck.arm(tmp_path, updater.Rollback("git", SHA), "1", "2")
    pending = healthcheck.begin(tmp_path)
    healthcheck.snapshot_database(tmp_path, db)
    db.set(MAIN_OWNER, "schema", 2)
    db.set(MAIN_OWNER, "prefix", "?")
    healthcheck.snapshot_database(tmp_path, db)
    db.close()

    assert healthcheck.rollback(tmp_path, pending, "migration error")
    restored = Database(path)
    assert restored.get(MAIN_OWNER, "schema") == 1
    assert restored.get(MAIN_OWNER, "prefix") == "!"
    assert not (service_state.directory(tmp_path) / healthcheck._DB_SNAPSHOT).exists()


def test_confirm_without_system_module_is_unhealthy(tmp_path):
    healthcheck.confirm(tmp_path, healthy=False)  # no update pending: nothing to check
    healthcheck.arm(tmp_path, updater.Rollback("git", SHA, branch="master"), "1.0.0", "dev 1.1.0-dev")
    with pytest.raises(healthcheck.UnhealthyError):
        healthcheck.confirm(tmp_path, healthy=False)
    assert healthcheck.is_pending(tmp_path)


def test_invalid_marker_cannot_fail_readiness(tmp_path):
    healthcheck.arm(tmp_path, updater.Rollback("git", SHA), "1", "2")
    (service_state.directory(tmp_path) / healthcheck.MARKER).write_text("not json", "utf-8")
    healthcheck.confirm(tmp_path, healthy=False)
    assert not healthcheck.is_pending(tmp_path)


def test_database_restore_failure_keeps_trial_code_installed(tmp_path, ran, monkeypatch):
    path = tmp_path / "uroboros.db"
    db = Database(path)
    db.set(MAIN_OWNER, "schema", 1)
    healthcheck.arm(tmp_path, updater.Rollback("git", SHA), "1", "2")
    pending = healthcheck.begin(tmp_path)
    healthcheck.snapshot_database(tmp_path, db)
    db.close()

    def fail_restore(self, snapshot):
        raise OSError("disk full")

    monkeypatch.setattr(Database, "replace_all", fail_restore)
    assert not healthcheck.rollback(tmp_path, pending, "failed trial")
    assert not ran
    assert (service_state.directory(tmp_path) / healthcheck._DB_SNAPSHOT).is_file()
    assert "disk full" in healthcheck.take_notice(tmp_path)["output"]


def test_marker_never_holds_commands(tmp_path):
    with pytest.raises(ValueError):
        healthcheck.arm(tmp_path, updater.Rollback("git", "; rm -rf ~"), "1.0.0", "x")
    (tmp_path / healthcheck.MARKER).write_text(
        json.dumps({"kind": "pip", "ref": "--index-url=http://evil x", "previous": "1", "target": "2", "attempts": 0})
    )
    assert healthcheck.begin(tmp_path) is None and not healthcheck.is_pending(tmp_path)
    (tmp_path / healthcheck.MARKER).write_text("not json")
    assert healthcheck.begin(tmp_path) is None


def test_modified_authenticated_marker_never_runs_rollback(tmp_path, ran):
    healthcheck.arm(tmp_path, updater.Rollback("git", SHA), "1.0.0", "origin/master")
    marker = service_state.directory(tmp_path) / healthcheck.MARKER
    state = json.loads(marker.read_text("utf-8"))
    state["record"]["rollback"]["ref"] = "b" * 40
    marker.write_text(json.dumps(state), "utf-8")
    assert healthcheck.begin(tmp_path) is None and not ran


def test_authenticated_marker_for_another_installation_never_rolls_back(tmp_path, ran, monkeypatch):
    healthcheck.arm(tmp_path, updater.Rollback("git", SHA), "1", "2")
    pending = healthcheck.begin(tmp_path)
    monkeypatch.setattr(healthcheck, "_identity", lambda kind: "local:git:a-different-checkout")
    assert not healthcheck.rollback(tmp_path, pending, "failed trial") and not ran
    assert not healthcheck.is_pending(tmp_path)


def test_modified_rollback_wheel_never_runs_pip(tmp_path, ran, monkeypatch):
    target = old_wheel(tmp_path, monkeypatch)
    healthcheck.arm(tmp_path, target, "1.0.0", "PyPI 1.1.0")
    pending = healthcheck.begin(tmp_path)
    wheel = updater.rollback_wheel(tmp_path, target)
    wheel.write_bytes(b"modified build")
    assert not healthcheck.rollback(tmp_path, pending, "boom") and not ran


def test_git_rollback_steps(tmp_path, ran):
    healthcheck.arm(tmp_path, updater.Rollback("git", SHA), "1.0.0", "origin/master")
    pending = healthcheck.begin(tmp_path)
    assert healthcheck.rollback(tmp_path, pending, "boom")
    assert len(ran) == 1 and ran[0][-3:] == ("reset", "--keep", SHA)

    ran.clear()
    healthcheck.arm(tmp_path, updater.Rollback("git", SHA, branch="master"), "1.0.0", "dev")
    pending = healthcheck.begin(tmp_path)
    healthcheck.rollback(tmp_path, pending, "boom")
    assert ran[0][-3:] == ("switch", "--no-guess", "master")


def test_pip_rollback_steps_and_notice(tmp_path, ran, monkeypatch):
    target = old_wheel(tmp_path, monkeypatch)
    wheel = updater.rollback_wheel(tmp_path, target)
    healthcheck.arm(tmp_path, target, "1.0.0", "PyPI 1.1.0")
    pending = healthcheck.begin(tmp_path)
    assert healthcheck.rollback(tmp_path, pending, "RuntimeError: boom")
    assert len(ran) == 1 and ran[0][-1] == str(wheel) and "--no-index" in ran[0] and "--no-deps" in ran[0]
    assert not wheel.exists()
    notice = healthcheck.take_notice(tmp_path)
    assert notice["ok"] and notice["previous"] == "1.0.0" and "boom" in notice["reason"]
    assert healthcheck.take_notice(tmp_path) is None


def test_failed_rollback_is_recorded(tmp_path, monkeypatch):
    monkeypatch.setattr(healthcheck, "_run", lambda step: (1, "error: local changes"))
    healthcheck.arm(tmp_path, updater.Rollback("git", SHA), "1.0.0", "origin/master")
    pending = healthcheck.begin(tmp_path)
    assert not healthcheck.rollback(tmp_path, pending, "boom")
    notice = healthcheck.take_notice(tmp_path)
    assert not notice["ok"] and "local changes" in notice["output"]
    assert not healthcheck.is_pending(tmp_path)


@pytest.fixture
def start(tmp_path, monkeypatch, ran):
    """``main.main`` with a fake ``run``: returns what happened after it."""
    monkeypatch.setattr(main, "get_data_dir", lambda: tmp_path)
    monkeypatch.setattr(main.logs, "setup", lambda path: None)
    monkeypatch.setattr(sys, "argv", ["uroboros"])
    monkeypatch.delenv(utils.SUPERVISED_ENV, raising=False)
    monkeypatch.setattr(utils, "IS_WINDOWS", False)
    state = {"runs": 0, "restarts": 0}
    monkeypatch.setattr(utils, "exec_restart", lambda: state.__setitem__("restarts", state["restarts"] + 1))

    def go(behaviour):
        async def fake_run(args):
            state["runs"] += 1
            await behaviour()

        monkeypatch.setattr(main, "run", fake_run)
        main.main()
        return state

    return go


def test_failed_start_after_update_rolls_back(tmp_path, start, ran):
    healthcheck.arm(tmp_path, updater.Rollback("git", SHA), "1.0.0", "origin/master")

    async def crash():
        raise RuntimeError("module system failed")

    state = start(crash)
    assert state == {"runs": 1, "restarts": 1}
    assert ran[0][-1] == SHA
    assert "module system failed" in healthcheck.take_notice(tmp_path)["reason"]


def test_repeated_silent_failures_roll_back_before_running(tmp_path, start, ran):
    healthcheck.arm(tmp_path, updater.Rollback("git", SHA), "1.0.0", "origin/master")
    for _ in range(healthcheck.MAX_ATTEMPTS):
        healthcheck.begin(tmp_path)  # starts killed before they could confirm or roll back

    async def never():
        raise AssertionError("must not run")

    state = start(never)
    assert state == {"runs": 0, "restarts": 1} and ran


def test_failure_without_pending_update_propagates(start, ran):
    async def crash():
        raise RuntimeError("boom")

    with pytest.raises(RuntimeError):
        start(crash)
    assert not ran


def test_failure_after_confirm_does_not_roll_back(tmp_path, start, ran):
    healthcheck.arm(tmp_path, updater.Rollback("git", SHA), "1.0.0", "origin/master")

    async def crash_later():
        healthcheck.confirm(tmp_path, healthy=True)
        raise RuntimeError("network")

    with pytest.raises(RuntimeError):
        start(crash_later)
    assert not ran


def test_transient_telegram_failure_preserves_trial(tmp_path, start, ran):
    healthcheck.arm(tmp_path, updater.Rollback("git", SHA), "1", "2")

    async def unavailable():
        raise healthcheck.TelegramUnavailable("Telegram temporarily unavailable")

    for _ in range(healthcheck.MAX_ATTEMPTS + 1):
        with pytest.raises(healthcheck.TelegramUnavailable):
            start(unavailable)
    assert not ran
    assert healthcheck.begin(tmp_path).attempts == 1


def test_failed_rollback_stops_instead_of_restarting(tmp_path, start, monkeypatch):
    monkeypatch.setattr(healthcheck, "_run", lambda step: (1, "nope"))
    healthcheck.arm(tmp_path, updater.Rollback("git", SHA), "1.0.0", "origin/master")

    async def crash():
        raise RuntimeError("boom")

    with pytest.raises(SystemExit, match="откатить её не удалось"):
        start(crash)


def test_ctrl_c_during_trial_does_not_roll_back(tmp_path, start, ran):
    healthcheck.arm(tmp_path, updater.Rollback("git", SHA), "1.0.0", "origin/master")

    async def interrupt():
        raise KeyboardInterrupt

    state = start(interrupt)
    assert state["restarts"] == 0 and not ran and healthcheck.is_pending(tmp_path)


def test_update_arms_health_check(builtin_loader, monkeypatch):
    monkeypatch.setattr(updater, "is_git_checkout", lambda: True)
    monkeypatch.delenv("UROBOROS_DOCKER", raising=False)
    system = builtin_loader.get_module("system")
    restarted = []

    async def fake_restart(message):
        restarted.append(message)

    system.restart = fake_restart

    async def install(update, *, data_dir):
        assert data_dir == builtin_loader.modules_dir.parent
        return updater.Rollback("git", SHA)

    monkeypatch.setattr(updater, "install", install)
    update = updater.Update(target="origin/master", label="origin/master", sha="b" * 40)
    asyncio.run(system._install(update, lambda text: utils.answer(FakeMessage(), text), FakeMessage()))
    data_dir = builtin_loader.modules_dir.parent
    pending = healthcheck.begin(data_dir)
    assert restarted and pending.rollback.ref == SHA and pending.target == "origin/master"


def test_rollback_is_reported_after_restart(builtin_loader, ran, monkeypatch):
    system = builtin_loader.get_module("system")
    data_dir = builtin_loader.modules_dir.parent
    healthcheck.arm(data_dir, old_wheel(data_dir, monkeypatch), "1.0.0", "PyPI 1.1.0")
    pending = healthcheck.begin(data_dir)
    healthcheck.rollback(data_dir, pending, "RuntimeError: boom")
    sent = []

    class Client:
        async def send_message(self, chat, text, **kwargs):
            sent.append((chat, text))

    system.client = Client()
    asyncio.run(system.on_load())
    ((chat, text),) = sent
    assert chat == "me" and "Обновление откачено" in text and "1.0.0" in text and "boom" in text
    asyncio.run(system.on_load())
    assert len(sent) == 1


@pytest.fixture(autouse=True)
def installation(monkeypatch):
    monkeypatch.setattr(healthcheck, "_identity", lambda kind: f"local:{kind}:new-version")
    monkeypatch.setattr(healthcheck, "_git_output", lambda *args: SHA)


def old_wheel(data_dir, monkeypatch):
    name = "uroboros_userbot-1.0.0-py3-none-any.whl"
    content = b"previous build"
    digest = hashlib.sha256(content).hexdigest()
    root = service_state.directory(data_dir) / digest
    root.mkdir(parents=True)
    (root / name).write_bytes(content)
    monkeypatch.setattr(updater, "restore_pip_origin", lambda ref: None)
    return updater.Rollback("pip", "uroboros-userbot==1.0.0", wheel=name, digest=digest)
