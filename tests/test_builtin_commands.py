import asyncio
import re

import pytest
from conftest import FakeMessage, builtin_globals

from uroboros import download
from uroboros.errors import LoadError

V1 = """
from uroboros import Module, command

class Demo(Module):
    @command("one")
    async def one(self, m):
        pass
"""
V2 = V1.replace('"one"', '"two"')


def run_command(loader, text):
    message = FakeMessage(text)
    name = text.split()[0][1:]
    asyncio.run(loader.get_command(name).func(message))
    return message.edits[-1]


def test_uplm_updates_changed_modules(builtin_loader, monkeypatch):
    loader = builtin_loader
    asyncio.run(loader.install(V1, "https://example.com/demo.py"))
    asyncio.run(loader.install(V1.replace("Demo", "Local").replace('"one"', '"loc"'), "file:local.py"))

    remote = {"https://example.com/demo.py": V1.encode()}

    async def fake_download(url):
        return remote[url]

    monkeypatch.setattr(download, "download", fake_download)

    text = run_command(loader, ".uplm")
    assert text.startswith("✅ <b>Обновлений нет") and "без изменений" in text and "из файла, пропущен" in text

    remote["https://example.com/demo.py"] = V2.encode()
    text = run_command(loader, ".uplm demo")
    assert text.startswith("🔃 <b>Обновить модули?") and "<b>Demo</b> · +1 −1" in text and "uplm --confirm " in text
    assert '-    @command("one")' in text and '+    @command("two")' in text
    assert loader.get_command("one") is not None

    confirm = "." + re.search(r"uplm --confirm [0-9a-f]{16}", text)[0]
    remote.clear()  # Confirming uses the sources already shown, even if the remote has changed.
    text = run_command(loader, confirm)
    assert text.startswith("✅") and "обновлён (+1 −1)" in text
    assert loader.get_command("one") is None
    assert loader.get_command("two") is not None
    assert "Подтверждение отсутствует" in run_command(loader, confirm)


def test_lm_stops_an_oversized_download_without_advertised_size(builtin_loader, monkeypatch):
    class Attachment(FakeMessage):
        class file:
            size = None
            name = "demo.py"

        async def get_reply_message(self):
            return None

        async def download_media(self, file):
            file.write(b"1234")
            file.write(b"5678")

    monkeypatch.setitem(builtin_globals("loader_cmds"), "MAX_SIZE", 4)
    with pytest.raises(LoadError, match="Файл модуля больше"):
        asyncio.run(builtin_loader.get_command("lm").func(Attachment(".lm")))
    assert not builtin_loader.installed()


def test_uplm_keeps_old_modules_when_one_update_cannot_activate(builtin_loader, monkeypatch):
    loader = builtin_loader
    sibling = V1.replace("Demo", "Other").replace('"one"', '"other"')
    asyncio.run(loader.install(V1, "https://example.com/demo.py"))
    asyncio.run(loader.install(sibling, "https://example.com/other.py"))
    newer = {"https://example.com/demo.py": V2, "https://example.com/other.py": "def invalid("}

    async def fake_download(url):
        return newer[url].encode()

    monkeypatch.setattr(download, "download", fake_download)
    assert "обновились" in run_command(loader, ".uplm -f")
    assert loader.get_command("one") and loader.get_command("other")
    assert loader.get_command("two") is None
    assert (loader.modules_dir / "demo.py").read_text("utf-8") == V1


def test_dlm_asks_before_installing_from_unknown_source(builtin_loader, monkeypatch):
    loader = builtin_loader
    url = "https://raw.githubusercontent.com/someone/mods/HEAD/demo.py"

    async def fake_download(u):
        assert u == url
        return V1.encode()

    monkeypatch.setattr(download, "download", fake_download)

    text = run_command(loader, ".dlm someone/mods/demo")
    lines = f"<code>{len(V1.splitlines())}</code>"
    assert "Установить модуль?" in text and lines in text and "dlm --confirm " in text
    assert loader.get_command("one") is None

    assert run_command(loader, ".dlm -f someone/mods/demo").startswith("✅")
    asyncio.run(loader.uninstall("Demo"))

    loader.get_module("loader").db.set("repos", ["Someone/Mods"])
    assert "версию из репозитория Someone/Mods" in run_command(loader, ".dlm someone/mods/demo")


def test_dlm_asks_before_first_install_from_connected_repo(builtin_loader, monkeypatch):
    loader = builtin_loader
    loader_module = loader.get_module("loader")

    async def fake_download(u):
        return V1.encode()

    monkeypatch.setattr(download, "download", fake_download)
    loader_module.db.set("repos", ["Someone/Mods"])

    text = run_command(loader, ".dlm demo")
    assert "Установить модуль?" in text and "версию из репозитория Someone/Mods" in text
    assert "dlm --confirm " in text and loader.get_command("one") is None

    assert run_command(loader, ".dlm -f demo").startswith("✅")
    asyncio.run(loader.uninstall("Demo"))
    assert "Установить модуль?" in run_command(loader, ".dlm demo")
    from uroboros import github

    monkeypatch.setattr(github, "resolve_commit", lambda repo, ref: "1" * 40)
    assert "Установить модуль?" in run_command(loader, ".dlm demo")
    assert run_command(loader, ".dlm -f demo").startswith("✅")
    assert run_command(loader, ".dlm demo").startswith("✅")
    asyncio.run(loader.uninstall("Demo"))

    run_command(loader, ".delrepo someone/mods")
    run_command(loader, ".addrepo someone/mods")
    assert "версию из репозитория" in run_command(loader, ".dlm demo")


def test_dlm_checks_repo_manifest(builtin_loader, monkeypatch):
    import hashlib
    import json

    from uroboros import github

    loader = builtin_loader
    remote = {"code": V1.encode()}
    manifest = {"modules": {"demo.py": hashlib.sha256(V1.encode()).hexdigest()}}

    async def fake_download(url):
        return remote["code"]

    monkeypatch.setattr(download, "download", fake_download)
    monkeypatch.setattr(github, "fetch_manifest", lambda repo, ref: json.dumps(manifest).encode())

    text = run_command(loader, ".dlm someone/mods/demo")
    assert "🔏 Совпадает с <code>manifest.json</code>" in text
    text = run_command(loader, ".dlm -f someone/mods/demo")
    assert text.startswith("✅") and "Файл совпадает с <code>manifest.json</code>" in text

    remote["code"] = V2.encode()
    text = run_command(loader, ".uplm demo")
    assert "не совпадает с manifest.json" in text and loader.get_command("one") is not None
    with pytest.raises(LoadError, match=r"не совпадает с manifest\.json"):
        run_command(loader, ".dlm -f someone/mods/demo")
    assert loader.get_command("two") is None

    # Files the manifest doesn't list install as before, just without the mark.
    asyncio.run(loader.uninstall("Demo"))
    text = run_command(loader, ".dlm -f someone/mods/other")
    assert text.startswith("✅") and "manifest.json" not in text


def test_search_in_connected_repos(builtin_loader, monkeypatch):
    from uroboros import github

    loader = builtin_loader
    listings = {"a/mods": ["weather", "WeatherPro", "notes"], "b/broken": None}
    calls = []

    def fake_list(repo):
        calls.append(repo)
        if listings[repo] is None:
            raise OSError("rate limit")
        return listings[repo]

    monkeypatch.setattr(github, "list_modules", fake_list)
    assert loader.get_module("loader")._repos() == ["asykixd/uroboros-modules"]  # официальные — по умолчанию
    assert "delrepo" in loader.commands and "Отключён" not in run_command(loader, ".delrepo asykixd/uroboros-modules")
    assert "Нет подключённых" in run_command(loader, ".search weather")

    loader.get_module("loader").db.set("repos", ["a/mods", "b/broken"])
    text = run_command(loader, ".search weather")
    assert "Найдено</b> · 2" in text and "dlm a/mods/WeatherPro" in text and "b/broken" in text
    assert "Ничего не нашлось" in run_command(loader, ".search radio")
    assert calls.count("a/mods") == 1  # список кешируется


def test_dlm_and_uplm_pin_github_commit(builtin_loader, monkeypatch):
    from uroboros import github

    loader = builtin_loader
    loader.get_module("loader").db.set("repos", ["someone/mods"])
    base = "https://raw.githubusercontent.com/someone/mods"
    sha1, sha2 = "1" * 40, "2" * 40
    state = {"sha": sha1}
    files = {f"{base}/{sha1}/demo.py": V1.encode(), f"{base}/{sha2}/demo.py": V2.encode()}
    downloads = []

    async def fake_download(url):
        downloads.append(url)
        return files[url]

    monkeypatch.setattr(download, "download", fake_download)
    monkeypatch.setattr(github, "resolve_commit", lambda repo, ref: state["sha"])

    assert run_command(loader, ".dlm -f someone/mods/demo").startswith("✅")
    assert downloads == [f"{base}/{sha1}/demo.py"]
    assert loader.installed()["demo"] == f"{base}/HEAD/demo.py"  # обновления — с HEAD
    assert loader.pins()["demo"] == f"{base}/{sha1}/demo.py"

    state["sha"] = sha2
    text = run_command(loader, ".dlm someone/mods/demo")
    assert "Установить модуль?" in text and "SHA-256" in text and loader.pins()["demo"] == f"{base}/{sha1}/demo.py"
    text = run_command(loader, ".uplm demo")
    assert f'📌 <a href="https://github.com/someone/mods/commit/{sha2}">2222222</a>' in text
    run_command(loader, ".uplm -f demo")
    assert loader.pins()["demo"] == f"{base}/{sha2}/demo.py"

    asyncio.run(loader.uninstall("Demo"))
    assert "demo" not in loader.pins()
