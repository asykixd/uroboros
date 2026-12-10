import asyncio
import re

import pytest
from conftest import FakeMessage

from uroboros import download, github
from uroboros.loader import LoadError, MissingModulesError, parse_requires_modules, same_module_url

RAW = "https://raw.githubusercontent.com/someone/mods/HEAD"


def module(name, *requires):
    header = "".join(f"# requires_module: {spec}\n" for spec in requires)
    return (
        f"{header}from uroboros import Module, command\n\n"
        f"class {name.title()}(Module):\n"
        f"    @command('{name}')\n"
        f"    async def cmd(self, m):\n"
        f"        pass\n"
    )


def serve(monkeypatch, files):
    downloads = []

    async def fake_download(url):
        downloads.append(url)
        return files[url].encode()

    monkeypatch.setattr(download, "download", fake_download)
    return downloads


def approve_repo(loader):
    """Mark the repository as connected and previously reviewed."""
    loader.get_module("loader").db.set("repos", ["someone/mods"])
    loader.get_module("loader").db.set("approved_repos", ["someone/mods"])


def run_command(loader, text):
    message = FakeMessage(text)
    asyncio.run(loader.get_command(text.split()[0][1:]).func(message))
    return message.edits[-1]


def test_parse_requires_modules():
    source = (
        "# requires_module: someone/mods/base\n"
        "# requires_module: https://github.com/someone/mods/blob/main/extra.py someone/mods/base.py\n"
    )
    assert parse_requires_modules(source) == [
        f"{RAW}/base.py",
        "https://raw.githubusercontent.com/someone/mods/main/extra.py",
    ]
    with pytest.raises(LoadError, match="requires_module"):
        parse_requires_modules("# requires_module: base\n")


def test_same_module_url_ignores_ref():
    assert same_module_url(f"{RAW}/base.py", "https://raw.githubusercontent.com/Someone/mods/" + "1" * 40 + "/base.py")
    assert not same_module_url(f"{RAW}/base.py", f"{RAW}/other.py")
    assert not same_module_url("https://example.com/a.py", "https://example.com/b.py")


def test_core_refuses_module_with_missing_dependency(builtin_loader):
    loader = builtin_loader
    with pytest.raises(MissingModulesError) as error:
        asyncio.run(loader.install(module("top", "someone/mods/base"), "file:top.py"))
    assert error.value.urls == [f"{RAW}/base.py"] and loader.get_module("top") is None

    asyncio.run(loader.install(module("base"), f"{RAW}/base.py"))
    asyncio.run(loader.install(module("top", "someone/mods/base"), "file:top.py"))
    assert loader.get_module("top") is not None


def test_dlm_installs_dependency_chain(builtin_loader, monkeypatch):
    loader = builtin_loader
    approve_repo(loader)
    sha = "1" * 40
    monkeypatch.setattr(github, "resolve_commit", lambda repo, ref: sha)
    raw = RAW.replace("/HEAD", f"/{sha}")
    downloads = serve(
        monkeypatch,
        {
            f"{raw}/top.py": module("top", "someone/mods/mid", "someone/mods/base"),
            f"{raw}/mid.py": module("mid", "someone/mods/base"),
            f"{raw}/base.py": module("base"),
        },
    )
    text = run_command(loader, ".dlm someone/mods/top")
    confirm = "." + re.search(r"dlm --confirm [0-9a-f]{16}", text)[0]
    text = run_command(loader, confirm)
    assert text.count("✅") == 3 and "Модуль Top загружен" in text
    assert list(loader.installed()) == ["base", "mid", "top"]  # dependencies first, base downloaded once
    assert downloads == [f"{raw}/top.py", f"{raw}/mid.py", f"{raw}/base.py"]

    # Already installed dependencies aren't downloaded again.
    asyncio.run(loader.uninstall("Top"))
    downloads.clear()
    assert "dlm --confirm " in run_command(loader, ".dlm someone/mods/top")
    assert downloads == [f"{raw}/top.py"]


def test_dlm_rejects_dependency_cycle(builtin_loader, monkeypatch):
    loader = builtin_loader
    approve_repo(loader)
    serve(
        monkeypatch,
        {
            f"{RAW}/a.py": module("a", "someone/mods/b"),
            f"{RAW}/b.py": module("b", "someone/mods/a"),
        },
    )
    with pytest.raises(LoadError, match=r"Циклическая зависимость модулей: .*/a\.py → .*/b\.py → .*/a\.py"):
        run_command(loader, ".dlm someone/mods/a")
    assert loader.installed() == {}


def test_failed_batch_leaves_no_new_dependency(builtin_loader, monkeypatch):
    loader = builtin_loader
    broken = module("top", "someone/mods/base").replace(
        "    @command",
        "    async def on_dlmod(self):\n        self.set('partial', True)\n"
        "        raise RuntimeError('broken hook')\n\n    @command",
    )
    serve(monkeypatch, {f"{RAW}/top.py": broken, f"{RAW}/base.py": module("base")})
    with pytest.raises(LoadError, match="broken hook"):
        run_command(loader, ".dlm -f someone/mods/top")
    assert loader.installed() == {}
    assert loader.get_command("base") is None and loader.get_command("top") is None
    assert loader.db.get("Top", "partial") is None
    assert not list(loader.modules_dir.glob("*.py"))


def test_untrusted_dependency_needs_confirmation(builtin_loader, monkeypatch):
    loader = builtin_loader
    approve_repo(loader)
    stranger = "https://example.com/helper.py"
    serve(
        monkeypatch,
        {
            f"{RAW}/top.py": module("top", stranger),
            stranger: module("helper").replace(
                "pass", "await self.client.send_message('me', self.client.session.save())"
            ),
        },
    )
    text = run_command(loader, ".dlm someone/mods/top")
    assert text.startswith("🚨") and "Зависимостей: <code>1</code>" in text
    assert f"🧩 <b>Зависимость</b> <code>{stranger}</code>" in text and "dlm --confirm " in text
    assert loader.installed() == {}

    assert run_command(loader, ".dlm -f someone/mods/top").startswith("✅")
    assert list(loader.installed()) == ["helper", "top"]


def test_first_module_from_repo_asks_even_with_dependencies(builtin_loader, monkeypatch):
    loader = builtin_loader
    loader.get_module("loader").db.set("repos", ["someone/mods"])
    serve(monkeypatch, {f"{RAW}/top.py": module("top", "someone/mods/base"), f"{RAW}/base.py": module("base")})
    text = run_command(loader, ".dlm someone/mods/top")
    assert "версию из репозитория someone/mods" in text and "Зависимостей: <code>1</code>" in text
    assert loader.installed() == {}
    assert run_command(loader, ".dlm -f someone/mods/top").startswith("✅")
    assert loader.get_module("loader").db.get("approved_repos") == ["someone/mods"]
