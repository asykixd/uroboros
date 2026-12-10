import asyncio

import pytest

from uroboros import download
from uroboros.database import LOADER_OWNER, Database
from uroboros.loader import Loader, LoadError, source_hash

LIB_URL = "https://example.com/libs/counter.py"
LIB = """
from uroboros import Library

class Counter(Library):
    loads = 0
    unloads = 0

    async def on_load(self):
        type(self).loads += 1

    async def on_unload(self):
        type(self).unloads += 1

    def hello(self):
        return "привет"
"""
PLAIN_LIB = "def double(x):\n    return x * 2\n"

USER = """
from uroboros import Module

class {name}(Module):
    async def on_load(self):
        self.lib = await self.import_lib("{url}")
"""


@pytest.fixture
def fetched(monkeypatch):
    sources = {LIB_URL: LIB.encode(), "https://example.com/plain.py": PLAIN_LIB.encode()}
    calls = []

    async def fake_download(url):
        calls.append(url)
        return sources[url]

    monkeypatch.setattr(download, "download", fake_download)
    return calls


def test_library_is_shared_and_unloaded_with_last_user(tmp_path, fetched):
    async def scenario():
        loader = Loader(None, Database(":memory:"), tmp_path / "modules")
        (a,) = await loader.install(USER.format(name="A", url=LIB_URL), "a")
        (b,) = await loader.install(USER.format(name="B", url=LIB_URL), "b")
        assert a.lib is b.lib
        assert a.lib.hello() == "привет"
        counter = type(a.lib)
        assert counter.loads == 1

        await loader.uninstall("a")
        assert LIB_URL in loader.libs and counter.unloads == 0
        await loader.uninstall("b")
        assert loader.libs == {} and counter.unloads == 1

    asyncio.run(scenario())
    assert fetched == [LIB_URL]


def test_library_source_is_cached_on_disk(tmp_path, fetched):
    db = Database(":memory:")

    async def load_once():
        loader = Loader(None, db, tmp_path / "modules")
        (inst,) = await loader.install(USER.format(name="A", url=LIB_URL), "a")
        await loader.unload_all()
        return inst

    asyncio.run(load_once())
    asyncio.run(load_once())
    assert fetched == [LIB_URL]
    assert len(list((tmp_path / "modules" / "libs").glob("*.py"))) == 1


def test_library_cache_is_rechecked_for_each_consumer(tmp_path, fetched):
    async def scenario():
        db = Database(":memory:")
        loader = Loader(None, db, tmp_path / "modules")
        await loader.install(USER.format(name="A", url=LIB_URL), "a")
        loader.lib_path(LIB_URL).write_text(LIB + "\n# local edit", "utf-8")
        with pytest.raises(LoadError, match="Хеш кеша библиотеки"):
            await loader.install(USER.format(name="B", url=LIB_URL), "b")
        await loader.unload_all()
        db.close()

    asyncio.run(scenario())


def test_unapproved_legacy_library_is_checked_against_source(tmp_path, fetched):
    async def scenario():
        db = Database(":memory:")
        loader = Loader(None, db, tmp_path / "modules")
        path = loader.lib_path(LIB_URL)
        path.parent.mkdir(parents=True)
        path.write_text(PLAIN_LIB, "utf-8")
        (inst,) = await loader.install(USER.format(name="A", url=LIB_URL), "a")
        assert inst.lib.hello() == "привет"
        assert path.read_text("utf-8") == LIB
        await loader.unload_all()
        db.close()

    asyncio.run(scenario())
    assert fetched == [LIB_URL]


def test_legacy_library_without_hash_or_pin_needs_approval(tmp_path, fetched):
    async def scenario():
        db = Database(":memory:")
        loader = Loader(None, db, tmp_path / "modules")
        path = loader.lib_path(LIB_URL)
        path.parent.mkdir(parents=True)
        path.write_text(LIB, "utf-8")
        db.set(LOADER_OWNER, "libs", {LIB_URL: path.name})
        with pytest.raises(LoadError, match="Нет одобренного SHA-256"):
            await loader.install(USER.format(name="A", url=LIB_URL), "a")
        await loader.update_lib(LIB_URL, LIB)
        (inst,) = await loader.install(USER.format(name="A", url=LIB_URL), "a")
        assert inst.lib.hello() == "привет"
        await loader.unload_all()
        db.close()

    asyncio.run(scenario())
    assert fetched == []


def test_plain_python_library(tmp_path, fetched):
    loader = Loader(None, Database(":memory:"), tmp_path / "modules")
    (inst,) = asyncio.run(loader.install(USER.format(name="A", url="https://example.com/plain.py"), "a"))
    assert inst.lib.double(21) == 42


def test_broken_library_fails_module_load(tmp_path, monkeypatch):
    async def fake_download(url):
        return b"def ("

    monkeypatch.setattr(download, "download", fake_download)
    loader = Loader(None, Database(":memory:"), tmp_path / "modules")
    with pytest.raises(LoadError, match="Синтаксическая ошибка в библиотеке"):
        asyncio.run(loader.install(USER.format(name="A", url="https://example.com/bad.py"), "a"))
    assert loader.get_module("a") is None


def test_failed_install_keeps_library_cache_and_db_unpublished(tmp_path, monkeypatch):
    async def fake_download(url):
        return LIB.replace("type(self).loads += 1", "self.db.set('loaded', True)").encode()

    monkeypatch.setattr(download, "download", fake_download)
    db = Database(":memory:")
    loader = Loader(None, db, tmp_path / "modules")
    source = USER.format(name="A", url=LIB_URL) + "        raise RuntimeError('boom')\n"
    with pytest.raises(LoadError, match="boom"):
        asyncio.run(loader.install(source, "a"))
    assert loader.lib_cache() == {}
    assert not loader.lib_path(LIB_URL).exists()
    assert db.get("lib.Counter", "loaded") is None
    db.close()


def test_dangerous_library_needs_trusted_module(tmp_path, monkeypatch):
    stealer = (
        "from uroboros import Library\n\nclass Evil(Library):\n"
        "    def steal(self, c):\n        return c._sender.auth_key\n"
    )

    async def fake_download(url):
        return stealer.encode()

    monkeypatch.setattr(download, "download", fake_download)
    loader = Loader(None, Database(":memory:"), tmp_path / "modules")
    user = USER.format(name="User", url=LIB_URL)
    with pytest.raises(LoadError, match="опасный код"):
        asyncio.run(loader.load_source(user, origin="https://example.com/user.py", stem="user"))
    assert loader.get_module("User") is None and not loader.libs

    loader.guard.set_trusted("user", True, source_hash(user))
    asyncio.run(loader.load_source(user, origin="https://example.com/user.py", stem="user"))
    assert type(loader.get_module("User").lib).__name__ == "Evil"


def test_github_library_is_pinned_and_updated_with_uplm(builtin_loader, monkeypatch):
    from conftest import FakeMessage

    from uroboros import github

    loader = builtin_loader
    base = "https://raw.githubusercontent.com/someone/libs"
    sha1, sha2 = "1" * 40, "2" * 40
    state = {"sha": sha1}
    files = {
        f"{base}/{sha1}/counter.py": LIB.encode(),
        f"{base}/{sha2}/counter.py": LIB.replace("привет", "здравствуй").encode(),
    }
    downloads = []

    async def fake_download(url):
        downloads.append(url)
        return files[url]

    monkeypatch.setattr(download, "download", fake_download)
    monkeypatch.setattr(github, "resolve_commit", lambda repo, ref: state["sha"])

    url = f"{base}/HEAD/counter.py"
    asyncio.run(loader.install(USER.format(name="A", url="someone/libs/counter"), "file:a.py"))
    assert downloads == [f"{base}/{sha1}/counter.py"]
    assert loader.lib_pins() == {url: f"{base}/{sha1}/counter.py"}
    assert loader.get_module("A").lib.hello() == "привет"

    def uplm(text):
        message = FakeMessage(text)
        asyncio.run(loader.get_command("uplm").func(message))
        return message.edits[-1]

    assert "<b>counter.py</b> (библиотека) — без изменений" in uplm(".uplm")

    state["sha"] = sha2
    text = uplm(".uplm a")
    assert text.startswith("🔃 <b>Обновить модули?") and "<b>counter.py</b> (библиотека) · +1 −1" in text
    assert f"/commit/{sha2}" in text and "здравствуй" in text
    assert loader.get_module("A").lib.hello() == "привет"

    assert "(библиотека) — обновлена (+1 −1)" in uplm(".uplm -f a")
    assert loader.lib_pins() == {url: f"{base}/{sha2}/counter.py"}
    assert loader.get_module("A").lib.hello() == "здравствуй"
