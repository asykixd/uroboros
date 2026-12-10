import asyncio
import sys

import pytest

from uroboros.database import Database
from uroboros.loader import Loader


class FakeMessage:
    """Своё исходящее сообщение: utils.answer его редактирует."""

    out = True
    chat_id = 1

    def __init__(self, text=""):
        self.raw_text = text
        self.edits = []

    async def edit(self, text, **kwargs):
        self.edits.append(text)
        return self


@pytest.fixture(autouse=True)
def close_databases(monkeypatch):
    """Тесты создают Database(":memory:") где угодно: закрываем все, чтобы не копились ResourceWarning."""
    opened = []
    init = Database.__init__

    def tracked(self, *args, **kwargs):
        init(self, *args, **kwargs)
        opened.append(self)

    monkeypatch.setattr(Database, "__init__", tracked)
    yield
    for db in opened:
        db.close()


@pytest.fixture
def builtin_loader(tmp_path):
    db = Database(":memory:")
    loader = Loader(None, db, tmp_path / "modules")
    asyncio.run(loader.load_all())
    yield loader
    db.close()


def builtin_globals(name):
    """Глобальные переменные встроенного модуля (их исполняют через exec, а не импортируют)."""
    return vars(sys.modules[f"uroboros.modules.{name}"])


@pytest.fixture(autouse=True)
def no_github_api(monkeypatch):
    """Тесты не ходят в сеть: SHA коммита не узнать, модули качаются по исходной ссылке."""
    from uroboros import github

    def offline(repo, ref):
        raise OSError("нет сети в тестах")

    monkeypatch.setattr(github, "resolve_commit", offline)
    monkeypatch.setattr(github, "fetch_manifest", lambda repo, ref: None)
