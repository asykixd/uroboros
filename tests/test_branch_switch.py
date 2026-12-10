"""`.dev on/off`: переключение между ветками master и dev на настоящем git (локальный origin, без сети)."""

import asyncio
import shutil
import subprocess

import pytest
from conftest import FakeMessage

from uroboros import healthcheck, update_dependencies, updater

pytestmark = pytest.mark.skipif(shutil.which("git") is None, reason="нужен git")
CHECKS = {}  # ответы pip и проверки импорта


def sh(cwd, *args):
    return subprocess.run(["git", "-C", str(cwd), *args], check=True, capture_output=True, text=True).stdout.strip()


def commit_version(repo, version):
    (repo / "uroboros").mkdir(exist_ok=True)
    (repo / "uroboros" / "__init__.py").write_text(f'__version__ = "{version}"\n', encoding="utf-8")
    sh(repo, "add", "-A")
    sh(repo, "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-qm", version)


@pytest.fixture
def repo(tmp_path, monkeypatch):
    """origin с ветками master (1.0.0) и dev (1.1.0-dev) и клон на master — папка бота."""
    origin = tmp_path / "origin"
    origin.mkdir()
    sh(origin, "init", "-q", "-b", "master")
    commit_version(origin, "1.0.0")
    sh(origin, "switch", "-qc", "dev")
    commit_version(origin, "1.1.0-dev")
    sh(origin, "switch", "-q", "master")

    clone = tmp_path / "bot"
    subprocess.run(["git", "clone", "-q", str(origin), str(clone)], check=True)
    monkeypatch.setattr(updater, "REPO_DIR", clone)
    monkeypatch.setattr(updater, "official_git_remote", lambda url: url == str(origin))

    real = updater.run_process
    CHECKS.clear()
    CHECKS.update({"pip": (0, ""), "-c": (0, "")})

    async def fake_run(*args):
        if args[0] == "git":
            return await real(*args)
        return next(answer for marker, answer in CHECKS.items() if marker in args)

    monkeypatch.setattr(updater, "run_process", fake_run)
    return clone


def version(repo):
    return (repo / "uroboros" / "__init__.py").read_text(encoding="utf-8").split('"')[1]


def test_switch_to_dev_and_back(repo):
    target = asyncio.run(updater.prepare_switch("dev", "1.0.0"))
    assert (target.previous, target.version) == ("master", "1.1.0-dev")
    asyncio.run(updater.switch(target))
    assert sh(repo, "rev-parse", "--abbrev-ref", "HEAD") == "dev" and version(repo) == "1.1.0-dev"

    target = asyncio.run(updater.prepare_switch("master", "1.1.0-dev"))
    asyncio.run(updater.switch(target))
    assert sh(repo, "rev-parse", "--abbrev-ref", "HEAD") == "master" and version(repo) == "1.0.0"

    # Локальная dev уже есть — переключение перематывает её на origin/dev.
    asyncio.run(updater.switch(asyncio.run(updater.prepare_switch("dev", "1.0.0"))))
    assert version(repo) == "1.1.0-dev"


def test_broken_branch_rolls_back(repo):
    CHECKS["-c"] = (1, "ImportError: boom")
    target = asyncio.run(updater.prepare_switch("dev", "1.0.0"))
    with pytest.raises(updater.InstallError) as error:
        asyncio.run(updater.switch(target))
    assert error.value.rolled_back and "boom" in error.value.output
    assert sh(repo, "rev-parse", "--abbrev-ref", "HEAD") == "master" and version(repo) == "1.0.0"


def test_switch_uses_revision_shown_for_confirmation(repo):
    target = asyncio.run(updater.prepare_switch("dev", "1.0.0"))
    origin = repo.parent / "origin"
    sh(origin, "switch", "-q", "dev")
    commit_version(origin, "1.2.0-dev")
    sh(repo, "fetch", "-q", "origin", "dev")
    assert sh(repo, "rev-parse", "origin/dev") != target.sha

    asyncio.run(updater.switch(target))
    assert sh(repo, "rev-parse", "HEAD") == target.sha
    assert sh(repo, "rev-parse", "--abbrev-ref", "--symbolic-full-name", "@{u}") == "origin/dev"


@pytest.mark.parametrize("after_switch", [False, True])
def test_interrupted_switch_never_checks_out_the_old_target_revision(repo, monkeypatch, after_switch):
    previous = sh(repo, "rev-parse", "HEAD")
    sh(repo, "branch", "--track", "dev", "origin/dev")
    origin = repo.parent / "origin"
    sh(origin, "switch", "-q", "dev")
    commit_version(origin, "1.2.0-dev")
    target = asyncio.run(updater.prepare_switch("dev", "1.0.0"))
    assert sh(repo, "rev-parse", "dev") != target.sha
    data_dir = repo.parent / "data"
    data_dir.mkdir()
    monkeypatch.setattr(update_dependencies, "installed", dict)
    real_git = updater.git

    class Interrupted(BaseException):
        pass

    async def git(*args):
        if args[0] == "switch":
            assert healthcheck.is_pending(data_dir)
            assert sh(repo, "rev-parse", "dev") == target.sha
            if after_switch:
                assert (await real_git(*args))[0] == 0
                assert sh(repo, "rev-parse", "HEAD") == target.sha
            raise Interrupted
        return await real_git(*args)

    monkeypatch.setattr(updater, "git", git)
    with pytest.raises(Interrupted):
        asyncio.run(updater.switch(target, data_dir=data_dir))
    pending = healthcheck.begin(data_dir)
    if after_switch:
        assert pending.rollback.branch == "master"
        assert pending.rollback.ref == previous and pending.attempts > healthcheck.MAX_ATTEMPTS
        assert healthcheck.rollback(data_dir, pending, "interrupted branch switch")
    else:
        assert pending is None
    assert sh(repo, "rev-parse", "--abbrev-ref", "HEAD") == "master"
    assert sh(repo, "rev-parse", "HEAD") == previous


def test_switch_leaves_branch_in_another_worktree_untouched(repo):
    previous = sh(repo, "rev-parse", "origin/dev")
    other = repo.parent / "other"
    sh(repo, "worktree", "add", "-b", "dev", str(other), "origin/dev")
    origin = repo.parent / "origin"
    sh(origin, "switch", "-q", "dev")
    commit_version(origin, "1.2.0-dev")
    target = asyncio.run(updater.prepare_switch("dev", "1.0.0"))
    with pytest.raises(updater.UpdateError):
        asyncio.run(updater.switch(target))
    assert sh(repo, "rev-parse", "--abbrev-ref", "HEAD") == "master"
    assert sh(other, "rev-parse", "HEAD") == previous
    assert version(other) == "1.1.0-dev"


@pytest.mark.parametrize("after_merge", [False, True])
def test_interrupted_fast_forward_is_bound_to_the_new_checkout(repo, monkeypatch, after_merge):
    previous = sh(repo, "rev-parse", "HEAD")
    commit_version(repo.parent / "origin", "1.0.1")
    update = asyncio.run(updater.check("beta"))
    data_dir = repo.parent / "data"
    data_dir.mkdir()
    monkeypatch.setattr(update_dependencies, "installed", dict)
    real_git = updater.git

    class Interrupted(BaseException):
        pass

    async def git(*args):
        if args[0] == "merge":
            assert healthcheck.is_pending(data_dir)
            if not after_merge:
                raise Interrupted
            assert (await real_git(*args))[0] == 0
            raise Interrupted
        return await real_git(*args)

    monkeypatch.setattr(updater, "git", git)
    with pytest.raises(Interrupted):
        asyncio.run(updater.install(update, data_dir=data_dir))
    pending = healthcheck.begin(data_dir)
    if after_merge:
        assert sh(repo, "rev-parse", "HEAD") == update.sha
        assert pending.rollback.ref == previous and pending.attempts > healthcheck.MAX_ATTEMPTS
        assert healthcheck.rollback(data_dir, pending, "interrupted install")
    else:
        assert pending is None
    assert sh(repo, "rev-parse", "HEAD") == previous


@pytest.mark.parametrize("arm_fails", [False, True])
def test_fast_forward_converts_prepared_marker_to_trial_or_undoes_it(repo, monkeypatch, arm_fails):
    previous = sh(repo, "rev-parse", "HEAD")
    commit_version(repo.parent / "origin", "1.0.1")
    update = asyncio.run(updater.check("beta"))
    data_dir = repo.parent / "data"
    data_dir.mkdir()
    monkeypatch.setattr(update_dependencies, "installed", dict)
    target = asyncio.run(updater.install(update, data_dir=data_dir))
    assert sh(repo, "rev-parse", "HEAD") == update.sha

    if arm_fails:

        def fail(*args):
            raise OSError("disk full")

        monkeypatch.setattr(healthcheck, "_save", fail)
        with pytest.raises(OSError, match="disk full"):
            healthcheck.arm(data_dir, target, "1.0.0", update.label)
        assert asyncio.run(healthcheck.undo_install(data_dir, target)) == (True, "")
        assert sh(repo, "rev-parse", "HEAD") == previous
    else:
        healthcheck.arm(data_dir, target, "1.0.0", update.label)
        assert healthcheck.begin(data_dir).attempts == 1
        healthcheck.confirm(data_dir, healthy=True)
        assert sh(repo, "rev-parse", "HEAD") == update.sha
    assert not healthcheck.is_pending(data_dir)


def test_refuses_same_branch_and_local_changes(repo):
    with pytest.raises(updater.UpdateError, match="Уже стоит ветка master"):
        asyncio.run(updater.prepare_switch("master", "1.0.0"))
    (repo / "uroboros" / "__init__.py").write_text("правка\n", encoding="utf-8")
    with pytest.raises(updater.UpdateError, match="изменённые файлы"):
        asyncio.run(updater.prepare_switch("dev", "1.0.0"))


@pytest.fixture
def system(builtin_loader, repo, monkeypatch):
    monkeypatch.setattr(updater, "is_git_checkout", lambda: True)
    monkeypatch.setattr(update_dependencies, "installed", dict)
    monkeypatch.delenv("UROBOROS_DOCKER", raising=False)
    module = builtin_loader.get_module("system")
    module.restarted = False

    async def fake_restart(message):
        module.restarted = True

    module.restart = fake_restart
    return module


def run(system, text):
    message = FakeMessage(text)
    asyncio.run(system.dev(message))
    return message.edits[-1]


def test_dev_command(system, repo):
    assert "🌿 <b>Ветка</b> <code>master</code>" in run(system, ".dev") and "dev on" in run(system, ".dev")

    text = run(system, ".dev on")
    assert "Перейти на сборку из ветки dev?" in text and "1.1.0-dev" in text and "dev --confirm " in text
    assert not system.restarted and sh(repo, "rev-parse", "--abbrev-ref", "HEAD") == "master"

    system.db.set("channel", "stable")
    run(system, ".dev on -f")
    assert system.restarted and sh(repo, "rev-parse", "--abbrev-ref", "HEAD") == "dev"
    assert system.db.get("channel") == "beta"

    healthcheck.confirm(system._data_dir, healthy=True)  # Simulate the readiness check after the restart.
    system.restarted = False
    run(system, ".dev off -f")
    assert system.restarted and sh(repo, "rev-parse", "--abbrev-ref", "HEAD") == "master"


def test_dev_command_reports_errors(system, repo):
    # UpdateError — LoadError: диспетчер покажет его текст с ❌.
    with pytest.raises(updater.UpdateError, match="Уже стоит ветка master"):
        run(system, ".dev off")
    assert run(system, ".dev nope").startswith("❌")


def test_diverged_branch_rolls_back(repo):
    sh(repo, "switch", "-q", "--track", "-c", "dev", "origin/dev")
    commit_version(repo, "9.9.9-dev")  # локальный коммит, которого нет в origin
    sh(repo, "switch", "-q", "master")
    sh(repo.parent / "origin", "switch", "-q", "dev")
    commit_version(repo.parent / "origin", "1.2.0-dev")
    sh(repo.parent / "origin", "switch", "-q", "master")
    target = asyncio.run(updater.prepare_switch("dev", "1.0.0"))
    with pytest.raises(updater.InstallError, match="расходится") as error:
        asyncio.run(updater.switch(target))
    assert error.value.rolled_back and sh(repo, "rev-parse", "--abbrev-ref", "HEAD") == "master"


def test_failed_dev_switch_keeps_channel(system, repo):
    CHECKS["-c"] = (1, "ImportError: boom")
    system.db.set("channel", "stable")
    assert "boom" in run(system, ".dev on -f")
    assert system.db.get("channel") == "stable" and not system.restarted
