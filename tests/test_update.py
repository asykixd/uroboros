import asyncio
import hashlib
import json
import sys
import zipfile
from importlib.metadata import PathDistribution
from pathlib import Path
from types import SimpleNamespace

import pytest
from conftest import FakeMessage
from fake_inline import FakeMessage as InlineMessage
from fake_inline import make_env, press
from packaging.version import Version

from uroboros import __version__, healthcheck, update_dependencies, updater

OLD_SHA, NEW_SHA = "a" * 40, "b" * 40


@pytest.fixture(autouse=True)
def fake_git_journal(monkeypatch):
    # The real checkout and pre-mutation journal are exercised in test_branch_switch.py.
    monkeypatch.setattr(healthcheck, "prepare_git_install", lambda *args, **kwargs: None)


class FakeGit:
    """Подмена git и pip: HEAD → target по шагам, ответы задаются в тесте."""

    def __init__(
        self, *, head=OLD_SHA, target=NEW_SHA, tags="", pip=(0, ""), check=(0, ""), reset=(0, ""), diverged=False
    ):
        self.head, self.target, self.tags = head, target, tags
        self.answers = {"pip": pip, "-c": check}
        self.reset = reset
        self.diverged = diverged
        self.calls = []

    async def __call__(self, *args):
        self.calls.append(args)
        if args[0] == "git":
            return self.git(args[3:])
        for marker, answer in self.answers.items():
            if marker in args:
                return answer
        raise AssertionError(args)

    def git(self, args):
        cmd = args[0]
        if cmd == "fetch":
            return 0, ""
        if cmd == "remote":
            return 0, updater.RELEASE_REMOTE
        if cmd == "hash-object":
            return 0, self.target
        if cmd == "rev-parse":
            if args[1] == "--abbrev-ref":
                return 0, "master"
            if args[1] == "FETCH_HEAD^{commit}":
                return 0, self.target if len(self.target) == 40 else "b" * 40
            return 0, self.head if args[1] == "HEAD" else self.target
        if cmd == "ls-remote":
            digest = self.target if len(self.target) == 40 else "b" * 40
            return 0, "\n".join(f"{digest}\trefs/tags/{tag}" for tag in self.tags.split())
        if cmd == "tag":
            return 0, self.tags
        if cmd == "merge-base":
            return (1, "") if self.diverged else (0, "")
        if cmd == "log":
            return 0, "bbb2 Вторая правка\nbbb1 Первая правка"
        if cmd == "merge":
            self.head = self.target
            return 0, "Fast-forward"
        if cmd == "reset":
            return self.reset
        raise AssertionError(args)

    def ran(self, marker):
        return [c for c in self.calls if marker in c]


@pytest.fixture
def system(builtin_loader, monkeypatch):
    monkeypatch.setattr(updater, "is_git_checkout", lambda: True)
    monkeypatch.setattr(healthcheck, "arm", lambda *args: None)
    monkeypatch.setattr(update_dependencies, "installed", dict)
    monkeypatch.delenv("UROBOROS_DOCKER", raising=False)
    module = builtin_loader.get_module("system")
    module.restarted = False

    async def fake_restart(message):
        module.restarted = True

    module.restart = fake_restart
    return module


def update(system, monkeypatch, fake, text=".update -f"):
    monkeypatch.setattr(updater, "run_process", fake)
    message = FakeMessage(text)
    asyncio.run(system.update(message))
    return message.edits[-1]


def test_already_up_to_date(system, monkeypatch):
    fake = FakeGit(head="aaa", target="aaa")
    assert update(system, monkeypatch, fake).startswith("✅ <b>Установлена последняя версия")
    assert not fake.ran("pip") and not system.restarted


def test_changelog_without_force(system, monkeypatch):
    fake = FakeGit()
    text = update(system, monkeypatch, fake, ".update")
    assert "Доступно обновление" in text and "Первая правка" in text and "update --confirm " in text
    assert not fake.ran("merge") and not system.restarted


def test_pip_failure_rolls_back(system, monkeypatch):
    fake = FakeGit(pip=(1, "error: can't find Rust compiler"))
    text = update(system, monkeypatch, fake)
    assert "Не удалось установить зависимости" in text and "Rust compiler" in text
    assert "Вернул прежнюю версию" in text
    reset = next(c for c in fake.calls if "reset" in c)
    assert reset[-2:] == ("--keep", OLD_SHA)
    assert not fake.ran("-c") and not system.restarted


def test_broken_new_version_rolls_back(system, monkeypatch):
    fake = FakeGit(check=(1, "ModuleNotFoundError: No module named 'aiogram'"))
    text = update(system, monkeypatch, fake)
    assert "Новая версия не запускается" in text and "aiogram" in text
    assert fake.ran("-c")[0][:2] == (sys.executable, "-c")
    assert not system.restarted


def test_failed_rollback_is_reported(system, monkeypatch):
    fake = FakeGit(pip=(1, "boom"), reset=(1, "local changes"))
    text = update(system, monkeypatch, fake)
    assert "Не удалось вернуть прежнюю версию" in text and "local changes" in text
    assert not system.restarted


def test_successful_update_restarts(system, monkeypatch):
    fake = FakeGit()
    update(system, monkeypatch, fake)
    assert system.restarted and fake.ran("merge")[0][-2:] == ("--ff-only", NEW_SHA)


def test_update_cannot_restart_without_a_rollback_marker(system, monkeypatch):
    undone = []

    def fail_arm(*args):
        raise OSError("disk full")

    async def undo_install(data_dir, target):
        undone.append(target.ref)
        return True, ""

    monkeypatch.setattr(healthcheck, "arm", fail_arm)
    monkeypatch.setattr(healthcheck, "undo_install", undo_install)
    assert "Вернул прежнюю версию" in update(system, monkeypatch, FakeGit())
    assert not system.restarted and undone == [OLD_SHA]


def test_diverged_is_reported(system, monkeypatch):
    fake = FakeGit(diverged=True)
    with pytest.raises(updater.UpdateError, match="расходится"):
        update(system, monkeypatch, fake)


def test_stable_channel_uses_latest_tag(system, monkeypatch):
    run = lambda text: update(system, monkeypatch, fake, text)  # noqa: E731
    fake = FakeGit(tags="v0.1.0b1 v0.3.0-dev v0.10.0-dev v0.3.0 junk")
    assert "stable" in run(".update channel stable")
    assert "v0.10.0-dev" in run(".update")
    assert updater.RELEASE_REMOTE in fake.ran("ls-remote")[0]
    assert not fake.ran("tag")
    assert "❌" in run(".update channel nightly")


def test_stable_channel_rejects_tag_that_changed_before_fetch(monkeypatch):
    fake = FakeGit(tags="v1.0.0")
    original = fake.git

    def changed(args):
        if args == ("rev-parse", "FETCH_HEAD^{commit}"):
            return 0, "c" * 40
        return original(args)

    fake.git = changed
    monkeypatch.setattr(updater, "run_process", fake)
    with pytest.raises(updater.UpdateError, match="изменился"):
        asyncio.run(updater.check("stable"))


def test_stable_git_install_checks_manifest_before_merge(tmp_path, monkeypatch):
    fake = FakeGit(tags="v1.2.0", target="b" * 40)
    monkeypatch.setattr(updater, "run_process", fake)
    monkeypatch.setattr(update_dependencies, "installed", dict)
    lock = b"qrcode==8.2\n"
    manifest = {
        "schema": 1,
        "repository": updater.GITHUB_REPO,
        "tag": "v1.2.0",
        "version": "1.2.0",
        "commit": "c" * 40,
        "sha256": {"constraints.txt": hashlib.sha256(lock).hexdigest()},
    }

    def fetch(url, limit, hosts):
        assert url.startswith(f"{updater.RELEASE_REMOTE}/releases/download/v1.2.0/")
        return json.dumps(manifest).encode() if url.endswith("/release.json") else lock

    monkeypatch.setattr(updater, "_release_fetch", fetch)
    update = asyncio.run(updater.check("stable"))
    with pytest.raises(updater.UpdateError, match="fetched commit"):
        asyncio.run(updater.install(update, data_dir=tmp_path))
    assert not fake.ran("merge") and not fake.ran("pip")

    manifest["commit"] = update.sha
    lock = b"changed\n"
    with pytest.raises(updater.UpdateError, match="downloaded constraints"):
        asyncio.run(updater.install(update, data_dir=tmp_path))
    assert not fake.ran("merge") and not fake.ran("pip")

    manifest["sha256"]["constraints.txt"] = hashlib.sha256(lock).hexdigest()

    async def wrong_blob(*args):
        if "hash-object" in args:
            return 0, "d" * 40
        return await fake(*args)

    monkeypatch.setattr(updater, "run_process", wrong_blob)
    with pytest.raises(updater.UpdateError, match="не совпадает с коммитом"):
        asyncio.run(updater.install(update, data_dir=tmp_path))
    assert not fake.ran("merge") and not fake.ran("pip")

    lock = b"qrcode==8.2\n"
    manifest["sha256"]["constraints.txt"] = hashlib.sha256(lock).hexdigest()

    async def verify(*args):
        if "--constraint" in args:
            path = Path(args[args.index("--constraint") + 1])
            assert path.read_bytes() == lock
        return await fake(*args)

    monkeypatch.setattr(updater, "run_process", verify)
    asyncio.run(updater.install(update, data_dir=tmp_path))
    assert fake.ran("merge") and fake.ran("--constraint")


def test_tag_order():
    assert updater.latest_tag(["v0.3.0", "v0.3.0-dev", "v0.2.9"]) == "v0.3.0"
    assert updater.latest_tag(["v1.0.0-dev", "v0.9.9"]) == "v1.0.0-dev"
    assert updater.latest_tag(["nope"]) is None


def test_docker_refuses(system, monkeypatch):
    monkeypatch.setenv("UROBOROS_DOCKER", "1")
    assert "docker compose" in update(system, monkeypatch, FakeGit(), ".update")


def test_notify_toggle(system, monkeypatch):
    assert "выключены" in update(system, monkeypatch, FakeGit(), ".update notify off")
    assert system.db.get("notify") is False


def test_daily_notification(system, monkeypatch):
    sent = []

    class Client:
        async def send_message(self, chat, text, **kwargs):
            sent.append((chat, text))

    system.client = Client()
    monkeypatch.setattr(updater, "run_process", FakeGit())
    asyncio.run(system.check_updates())
    asyncio.run(system.check_updates())  # второй раз за сутки не проверяет
    assert len(sent) == 1 and sent[0][0] == "me" and "Первая правка" in sent[0][1]

    system.db.set("last_check", 0)
    asyncio.run(system.check_updates())  # то же обновление второй раз не присылается
    assert len(sent) == 1


def test_inline_confirmation(tmp_path, monkeypatch):
    env = make_env(tmp_path, builtins=True)
    monkeypatch.setattr(updater, "is_git_checkout", lambda: True)
    monkeypatch.setattr(healthcheck, "arm", lambda *args: None)
    monkeypatch.setattr(update_dependencies, "installed", dict)
    monkeypatch.delenv("UROBOROS_DOCKER", raising=False)
    fake = FakeGit()
    monkeypatch.setattr(updater, "run_process", fake)
    restarted = []

    async def fake_restart(client):
        restarted.append(True)

    monkeypatch.setattr("uroboros.utils.restart", fake_restart)
    asyncio.run(env.loader.get_command("update").func(InlineMessage(".update")))
    assert not fake.ran("merge")
    press(env.manager, "✅ Обновить")
    assert fake.ran("merge") and restarted == [True]
    assert env.bot.edits()[-1]["text"] == "🔄 <b>Обновлено</b> · перезапуск..."
    env.db.close()


def test_version_key_and_latest_release():
    assert updater.version_key("1.1.0") > updater.version_key("1.1.0.dev0") > updater.version_key("1.0.9")
    assert updater.version_key("1.1.0-dev") == updater.version_key("1.1.0.dev0")
    releases = {
        "1.0.0": [{"yanked": False}],
        "1.1.0.dev0": [{"yanked": False}],
        "1.0.1": [{"yanked": True}],
        "0.9.0": [],
        "junk": [{}],
    }
    assert updater.latest_release(releases, "stable") == "1.0.0"
    assert updater.latest_release(releases, "beta") == "1.1.0.dev0"


@pytest.fixture
def pip_install(monkeypatch):
    monkeypatch.setattr(updater, "is_git_checkout", lambda: False)
    monkeypatch.setattr(updater, "distribution", lambda: "uroboros-userbot")
    monkeypatch.setattr(updater, "_pypi_releases", lambda dist: {"1.0.0": [{}], "1.2.0": [{}], "1.3.0.dev0": [{}]})


def test_check_pip(pip_install):
    update = asyncio.run(updater.check_pip("stable", "1.0.0"))
    assert update.target == "uroboros-userbot==1.2.0" and update.label == "PyPI 1.2.0"
    assert asyncio.run(updater.check_pip("beta", "1.0.0")).target.endswith("==1.3.0.dev0")
    assert asyncio.run(updater.check_pip("stable", "1.2.0")) is None


def test_pip_release_requires_matching_manifest_pypi_and_bytes(tmp_path, monkeypatch):
    resource = "uroboros_userbot-1.2.0-py3-none-any.whl"
    wheel = b"verified test bytes"
    constraints = b"qrcode==8.2\n"
    digest = hashlib.sha256(wheel).hexdigest()
    commit = "a" * 40
    manifest = {
        "schema": 1,
        "repository": updater.GITHUB_REPO,
        "tag": "v1.2.0",
        "version": "1.2.0",
        "commit": commit,
        "sha256": {resource: digest, "constraints.txt": hashlib.sha256(constraints).hexdigest()},
    }
    url = f"https://files.pythonhosted.org/packages/{resource}"
    response = {"urls": [{"url": url, "filename": resource, "digests": {"sha256": digest}}]}
    commit_constraints = constraints

    def fetch(name, limit, hosts):
        if name.endswith("/release.json"):
            return json.dumps(manifest).encode()
        if name.endswith("/json"):
            return json.dumps(response).encode()
        if name.startswith(updater.github.RAW):
            assert f"/{commit}/" in name
            return commit_constraints
        if name.endswith("/constraints.txt"):
            return constraints
        assert name == url
        return wheel

    def resolve(repo, tag):
        assert repo == updater.GITHUB_REPO and tag == "refs/tags/v1.2.0"
        return commit

    monkeypatch.setattr(updater, "_release_fetch", fetch)
    monkeypatch.setattr(updater.github, "resolve_commit", resolve)
    spec = "uroboros-userbot==1.2.0"
    command = updater._prepare_pip_release(spec, tmp_path)
    assert command[-3:] == ("--constraint", str(tmp_path / "constraints.txt"), str(tmp_path / resource))
    assert (tmp_path / resource).read_bytes() == wheel
    assert (tmp_path / "constraints.txt").read_bytes() == constraints

    commit_constraints = b"qrcode==8.1\n"
    with pytest.raises(updater.UpdateError, match="differ from the official commit"):
        updater._prepare_pip_release(spec, tmp_path)

    wheel = b"modified file"
    with pytest.raises(updater.UpdateError, match="downloaded bytes"):
        updater._prepare_pip_release(spec, tmp_path)


def test_install_pip_rolls_back(pip_install, monkeypatch):
    calls = []

    async def fake_run(*args):
        calls.append(args)
        return (1, "boom") if args[1] == "-c" else (0, "")

    monkeypatch.setattr(updater, "run_process", fake_run)
    update = asyncio.run(updater.check_pip("stable", "1.0.0"))
    with pytest.raises(updater.InstallError) as error:
        asyncio.run(updater.install_pip(update, "1.0.0"))
    assert error.value.rolled_back and error.value.stage == "Новая версия не запускается"
    assert calls[0][-1] == "uroboros-userbot==1.2.0" and calls[-1][-1] == "uroboros-userbot==1.0.0"


def test_update_command_from_pypi(builtin_loader, pip_install, monkeypatch):
    monkeypatch.delenv("UROBOROS_DOCKER", raising=False)
    system = builtin_loader.get_module("system")
    system.db.set("channel", "stable")
    message = FakeMessage(".update")
    asyncio.run(system.update(message))
    assert "PyPI 1.2.0" in message.edits[-1] and "релизах на GitHub" in message.edits[-1]

    message = FakeMessage(".dev")
    asyncio.run(system.dev(message))
    assert "<code>master</code>" in message.edits[-1]


@pytest.fixture
def pip_dev(pip_install, monkeypatch):
    """pip-установка, переключаемая между PyPI и архивами dev; ``state["url"]`` — direct_url.json."""
    state = {"url": "", "calls": [], "fail": None}

    async def dev_head():
        return NEW_SHA

    async def source(url):
        assert url.endswith(f"/{NEW_SHA}/uroboros/__init__.py")
        return '__version__ = "1.3.0-dev"\n'

    async def fake_run(*args):
        state["calls"].append(args)
        if state["fail"] and state["fail"] in args:
            return 1, "boom"
        return 0, ""

    monkeypatch.setattr(updater, "_direct_url", lambda: state["url"])
    monkeypatch.setattr(updater, "_dev_head", dev_head)
    monkeypatch.setattr(updater, "download_source", source)
    monkeypatch.setattr(updater, "run_process", fake_run)
    monkeypatch.setattr(updater, "_compare", lambda old, new: ["bbbbbbb Новое", "ccccccc Ещё"])
    return state


def test_pip_branch_from_direct_url(pip_dev):
    assert updater.pip_branch() == "master" and updater.pip_commit() is None
    pip_dev["url"] = updater.archive_url(OLD_SHA)
    assert updater.pip_branch() == "dev" and updater.pip_commit() == OLD_SHA
    pip_dev["url"] = "https://example.com/archive/" + OLD_SHA + ".zip"
    assert updater.pip_commit() is None


def test_rollback_wheel_captures_installed_archive_without_network(tmp_path, monkeypatch):
    site = tmp_path / "installed"
    info = site / "uroboros_userbot-1.1.0.dev0.dist-info"
    info.mkdir(parents=True)
    (site / "uroboros.py").write_bytes(b"# bytes from the running installation\n")
    (info / "METADATA").write_text("Name: uroboros-userbot\nVersion: 1.1.0.dev0\n", "ascii")
    (info / "WHEEL").write_text("Wheel-Version: 1.0\nRoot-Is-Purelib: true\nTag: py3-none-any\n", "ascii")
    origin = updater.archive_url(OLD_SHA)
    (info / "direct_url.json").write_text(json.dumps({"url": origin}), "ascii")
    (info / "RECORD").write_text(
        "uroboros.py,,\n" + "".join(f"{info.name}/{name},,\n" for name in ("METADATA", "WHEEL", "direct_url.json")),
        "ascii",
    )
    monkeypatch.setattr(updater, "distribution", lambda: updater.DIST_NAME)
    monkeypatch.setattr(updater.importlib.metadata, "distribution", lambda name: PathDistribution(info))
    data = tmp_path / "data"
    data.mkdir()
    rollback = updater._prepare_wheel(data, "1.1.0-dev")
    assert rollback.ref == origin
    with zipfile.ZipFile(updater.rollback_wheel(data, rollback)) as wheel:
        assert wheel.read("uroboros.py") == b"# bytes from the running installation\n"
        assert f"{info.name}/direct_url.json" not in wheel.namelist()
    with pytest.raises(updater.UpdateError, match="версия Uroboros изменилась"):
        updater._prepare_wheel(data, "1.0.0")

    (info / "direct_url.json").write_text('{"url": 123}', "ascii")
    assert updater.official_installation() is None


def test_pip_switch_to_dev_and_back(pip_dev):
    target = asyncio.run(updater.prepare_switch_pip("dev", "1.2.0"))
    assert (target.previous, target.version, target.spec) == ("master", "1.3.0-dev", updater.archive_url(NEW_SHA))
    asyncio.run(updater.switch_pip(target))
    first, second, check = pip_dev["calls"]
    assert "--force-reinstall" in first and "--no-deps" in first and first[-1] == target.spec
    assert "--force-reinstall" not in second and second[-1] == target.spec and "-c" in check

    pip_dev["url"], pip_dev["calls"] = target.spec, []
    with pytest.raises(updater.UpdateError, match="Уже стоит ветка dev"):
        asyncio.run(updater.prepare_switch_pip("dev", "1.3.0-dev"))
    target = asyncio.run(updater.prepare_switch_pip("master", "1.3.0-dev"))
    assert (target.previous, target.spec) == ("dev", "uroboros-userbot==1.2.0")


def test_pip_switch_rolls_back_to_dev_archive(pip_dev):
    pip_dev["url"] = updater.archive_url(OLD_SHA)
    target = asyncio.run(updater.prepare_switch_pip("master", "1.3.0-dev"))
    pip_dev["fail"] = "-c"
    with pytest.raises(updater.InstallError) as error:
        asyncio.run(updater.switch_pip(target))
    assert error.value.rolled_back
    assert pip_dev["calls"][-1][-1] == updater.archive_url(OLD_SHA)


def test_check_pip_on_dev_follows_commits(pip_dev):
    pip_dev["url"] = updater.archive_url(OLD_SHA)
    update = asyncio.run(updater.check_pip("stable", "1.3.0-dev"))
    assert update.target == updater.archive_url(NEW_SHA) and update.label == "dev bbbbbbb"
    assert update.commits == ["bbbbbbb Новое", "ccccccc Ещё"]
    pip_dev["url"] = updater.archive_url(NEW_SHA)
    assert asyncio.run(updater.check_pip("beta", "1.3.0-dev")) is None


def test_dev_command_on_pip(builtin_loader, pip_dev, monkeypatch):
    monkeypatch.delenv("UROBOROS_DOCKER", raising=False)
    installed_version = str(Version(__version__))
    monkeypatch.setattr(updater, "official_installation", lambda: f"uroboros-userbot=={installed_version}")
    monkeypatch.setattr(
        updater.importlib.metadata, "distribution", lambda name: SimpleNamespace(version=installed_version)
    )

    def pack(dist, directory, limit):
        wheel = directory / f"uroboros_userbot-{installed_version}-py3-none-any.whl"
        wheel.write_bytes(b"previous build")
        return wheel, limit

    monkeypatch.setattr(update_dependencies, "pack_installed_wheel", pack)

    async def prepare_dependencies(data_dir):
        assert data_dir == builtin_loader.modules_dir.parent
        return ""

    monkeypatch.setattr(updater, "_prepare_dependencies", prepare_dependencies)
    system = builtin_loader.get_module("system")
    restarted = []

    async def fake_restart(message):
        restarted.append(message)

    system.restart = fake_restart
    message = FakeMessage(".dev on -f")
    asyncio.run(system.dev(message))
    assert restarted and any(updater.archive_url(NEW_SHA) in call for call in pip_dev["calls"]), message.edits
    assert system.db.get("channel") == "beta"
