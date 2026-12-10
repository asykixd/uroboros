import asyncio
import sqlite3
from contextlib import closing

import pytest

from uroboros import download
from uroboros.database import LOADER_OWNER, Database, ModuleDB
from uroboros.dispatcher import parse_command
from uroboros.loader import Loader, LoadError, check_requires, parse_requires
from uroboros.types import ConfigValue, ModuleConfig
from uroboros.validators import Boolean, Integer, ValidationError

DEMO = '''
from uroboros import Module, ModuleConfig, ConfigValue, command, watcher, validators

class Demo(Module):
    """Тестовый модуль"""

    def __init__(self):
        self.config = ModuleConfig(ConfigValue("count", 1, "сколько", validators.Integer(minimum=0)))
        self.loaded = False

    async def on_load(self):
        self.loaded = True

    @command("hi", aliases=["hello"])
    async def hi(self, message):
        """— поздороваться"""

    @watcher(only_incoming=True)
    async def watch(self, message):
        pass
'''


def run(coro):
    return asyncio.run(coro)


@pytest.fixture
def db():
    database = Database(":memory:")
    yield database
    database.close()


@pytest.fixture
def loader(db, tmp_path):
    return Loader(None, db, tmp_path / "modules")


# --- парсер команд ---


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        (".ping", ("ping", "")),
        (".E print(1)\nprint(2)", ("e", "print(1)\nprint(2)")),
        ("!!dlm https://x", None),
        (". ping", None),
        (".", None),
        ("ping", None),
    ],
)
def test_parse_command(text, expected):
    assert parse_command(text, ".") == expected


def test_parse_command_multichar_prefix():
    assert parse_command("!!dlm url", "!!") == ("dlm", "url")


def test_parse_requires():
    assert parse_requires("# requires: requests  aiofiles\nimport x\n#requires: pillow") == [
        "requests",
        "aiofiles",
        "pillow",
    ]


# --- БД и конфиг ---


def test_database_roundtrip(tmp_path):
    path = tmp_path / "db.sqlite"
    database = Database(path)
    database.set("mod", "key", {"a": (1, 2)})
    value = database.get("mod", "key")
    value["a"].append(3)  # изменение копии не трогает кеш
    assert database.get("mod", "key") == {"a": [1, 2]}
    database.close()

    database = Database(path)
    assert database.get("mod", "key") == {"a": [1, 2]}
    database.delete("mod", "key")
    assert database.get("mod", "key", "def") == "def"
    database.close()


@pytest.mark.parametrize("readonly", [False, True])
def test_database_closes_connection_when_loading_invalid_data(tmp_path, monkeypatch, readonly):
    path = tmp_path / "invalid.db"
    with closing(Database(path)) as db:
        db._conn.execute("INSERT INTO kv VALUES ('test', 'bad', 'invalid JSON')")
        db._conn.commit()

    connect = sqlite3.connect
    opened = []

    def track(*args, **kwargs):
        conn = connect(*args, **kwargs)
        opened.append(conn)
        return conn

    monkeypatch.setattr(sqlite3, "connect", track)
    with pytest.raises(ValueError):
        Database(path, readonly=readonly)
    assert len(opened) == 1
    with closing(opened[0]) as conn, pytest.raises(sqlite3.ProgrammingError, match="closed database"):
        conn.execute("SELECT 1")


def test_module_config(db):
    config = ModuleConfig(
        ConfigValue("n", 5, validator=Integer(minimum=1)),
        ConfigValue("on", False, validator=Boolean()),
    )
    config._bind(ModuleDB(db, "M"))
    assert config["n"] == 5
    config["n"] = "7"
    config["on"] = "да"
    assert (config["n"], config["on"]) == (7, True)
    with pytest.raises(ValidationError):
        config["n"] = "0"
    config.reset("n")
    assert config["n"] == 5


# --- загрузчик ---


def test_load_builtins(loader):
    run(loader.load_all())
    for name in ("help", "loader", "settings", "config", "eval", "system", "backup"):
        assert loader.get_module(name) is not None, name
        assert loader.get_module(name).is_builtin
    assert loader.get_command("ping") is not None
    assert loader.get_command("modules").name == "help"


def test_install_and_uninstall(loader, db, tmp_path):
    (inst,) = run(loader.install(DEMO, "https://example.com/demo.py"))
    assert inst.loaded
    assert loader.get_command("hello").module is inst
    assert len(loader.watchers) == 1
    assert (tmp_path / "modules" / "demo.py").exists()
    assert db.get(LOADER_OWNER, "installed") == {"demo": "https://example.com/demo.py"}

    inst.config["count"] = "3"
    assert db.get("Demo", "__config__") == {"count": 3}

    run(loader.uninstall("DEMO"))
    assert loader.get_module("demo") is None
    assert loader.get_command("hi") is None
    assert loader.watchers == []
    assert not (tmp_path / "modules" / "demo.py").exists()
    assert db.get(LOADER_OWNER, "installed") == {}


def test_reinstall_replaces(loader):
    run(loader.install(DEMO, "a"))
    (inst,) = run(loader.install(DEMO.replace('"hi"', '"hey"'), "b"))
    assert loader.get_command("hi") is None
    assert loader.get_command("hey").module is inst
    assert len(loader.watchers) == 1


def test_reinstall_from_same_source_can_rename_the_module(loader):
    origin = "https://example.com/demo.py"
    run(loader.install(DEMO, origin))
    (replacement,) = run(loader.install(DEMO.replace("class Demo", "class Renamed"), origin))
    assert loader.get_module("demo") is None
    assert loader.get_command("hi").module is replacement
    assert loader.installed() == {"demo": origin}


def test_duplicate_module_names_are_rejected_before_registration(loader):
    source = DEMO + '\nclass Other(Module):\n    name = "Demo"\n'
    with pytest.raises(LoadError, match="Demo"):
        run(loader.install(source, "file:demo.py"))
    assert loader.modules == {}
    assert loader.commands == {}
    assert loader.installed() == {}


def test_persisted_modules_load_after_restart(loader, db, tmp_path):
    run(loader.install(DEMO, "a"))
    fresh = Loader(None, db, tmp_path / "modules")
    run(fresh.load_all())
    assert fresh.get_module("demo") is not None
    assert fresh.get_module("demo").config["count"] == 1


def test_cannot_replace_builtin(loader):
    run(loader.load_all())
    src = "from uroboros import Module\nclass Help(Module):\n    pass\n"
    with pytest.raises(LoadError, match="встроенный"):
        run(loader.install(src, "x"))


def test_command_conflict(loader):
    (demo,) = run(loader.install(DEMO, "a"))
    src = DEMO.replace("class Demo", "class Other")
    with pytest.raises(LoadError, match="уже занята"):
        run(loader.install(src, "b"))
    assert loader.get_module("other") is None
    (other,) = run(loader.install(src.replace('"hi", aliases=["hello"]', '"other"'), "b"))
    with pytest.raises(LoadError, match="уже занята"):
        run(loader.install(DEMO.replace('aliases=["hello"]', 'aliases=["other"]'), "a"))
    assert loader.get_command("hello").module is demo
    assert loader.get_command("other").module is other
    assert loader.installed() == {"demo": "a", "other": "b"}


def test_bad_sources(loader):
    with pytest.raises(LoadError, match="Синтаксическая"):
        run(loader.install("def (", "x"))
    with pytest.raises(LoadError, match="нет ни одного"):
        run(loader.install("x = 1", "x"))
    with pytest.raises(LoadError, match="зависимости"):
        run(loader.install("import definitely_missing_pkg_xyz", "x"))


def test_failing_on_load_is_unloaded(loader):
    src = (
        "from uroboros import Module, command\n"
        "class Bad(Module):\n"
        "    async def on_load(self):\n"
        "        raise RuntimeError('boom')\n"
        "    @command('bad')\n"
        "    async def bad(self, m): pass\n"
    )
    with pytest.raises(LoadError, match="boom"):
        run(loader.install(src, "x"))
    assert loader.get_module("bad") is None
    assert loader.get_command("bad") is None


def test_unload_all_calls_on_unload_in_reverse_order(loader):
    src = (
        "from uroboros import Module\n"
        "class {name}(Module):\n"
        "    async def on_unload(self):\n"
        "        self.loader.unloaded.append(self.name)\n"
    )
    loader.unloaded = []
    run(loader.load_all())
    run(loader.install(src.format(name="First"), "a"))
    run(loader.install(src.format(name="Second"), "b"))
    run(loader.unload_all())
    assert loader.unloaded == ["Second", "First"]
    assert loader.modules == {} and loader.commands == {}


def test_get_set_shortcuts(loader, db):
    src = "from uroboros import Module\nclass Store(Module):\n    pass\n"
    (inst,) = run(loader.install(src, "x"))
    assert inst.get("missing", 5) == 5
    inst.set("key", [1, 2])
    assert inst.get("key") == [1, 2]
    assert db.get("Store", "key") == [1, 2]


def test_on_dlmod_only_on_first_install(loader, tmp_path):
    src = (
        "from uroboros import Module\n"
        "class Setup(Module):\n"
        "    async def on_dlmod(self):\n"
        "        self.set('runs', self.get('runs', 0) + 1)\n"
    )
    run(loader.install(src, "a"))
    run(loader.install(src, "a"))
    fresh = Loader(None, loader.db, tmp_path / "modules")
    run(fresh.load_all())
    assert fresh.get_module("setup").get("runs") == 1


def test_failing_on_dlmod_cancels_install(loader, db):
    src = (
        "from uroboros import Module\n"
        "class Broken(Module):\n"
        "    async def on_dlmod(self):\n"
        "        raise RuntimeError('нет сети')\n"
    )
    with pytest.raises(LoadError, match="первой настройке"):
        run(loader.install(src, "a"))
    assert loader.get_module("broken") is None
    assert db.get(LOADER_OWNER, "installed", {}) == {}


def test_hikka_check_ignores_normal_modules(loader):
    src = "# from .. import loader — в комментарии не считается\n" + DEMO.replace("Demo", "Normal").replace(
        '"hi", aliases=["hello"]', '"normal"'
    )
    run(loader.install(src, "x"))


@pytest.mark.parametrize("spec", ["requests", "pillow>=10", "httpx[http2]==0.27.*", "a-b.c_d", "x>=1,<2", "Py~=3.1"])
def test_requires_accepts_package_names(spec):
    check_requires(f"# requires: {spec}\n")


@pytest.mark.parametrize(
    "spec",
    ["git+https://github.com/x/y", "-e", "--index-url=https://evil", "./local", "https://x/y.whl", "pkg@https://x"],
)
def test_requires_rejects_urls_and_options(spec):
    with pytest.raises(LoadError, match="только имена пакетов"):
        check_requires(f"# requires: {spec}\n")


def test_download_requires_https():
    with pytest.raises(LoadError, match="публичные HTTPS-адреса"):
        asyncio.run(download.download("http://example.com/mod.py"))


def test_system_exit_in_module_is_a_load_error(loader):
    with pytest.raises(LoadError, match="SystemExit"):
        asyncio.run(loader.load_source("raise SystemExit(1)\n", origin="file:x.py"))
    source = (
        "from uroboros import Module\n"
        "class Quitter(Module):\n"
        "    async def on_load(self):\n"
        "        raise SystemExit(2)\n"
    )
    with pytest.raises(LoadError, match="SystemExit"):
        asyncio.run(loader.load_source(source, origin="file:q.py"))
    assert loader.get_module("quitter") is None


def test_failed_update_restores_previous_version(loader):
    run(loader.install(DEMO, "a"))
    broken = DEMO.replace("self.loaded = True", "raise RuntimeError('boom')").replace('"hi"', '"hey"')
    with pytest.raises(LoadError, match="boom"):
        run(loader.install(broken, "b"))
    assert loader.get_command("hi").module.loaded and loader.get_command("hey") is None
    assert loader.installed() == {"demo": "a"}

    bad_init = DEMO.replace("self.loaded = False", "self.loaded = 1 / 0")
    with pytest.raises(LoadError, match="ZeroDivisionError"):
        run(loader.install(bad_init, "c"))
    assert loader.get_command("hi") is not None


def test_failed_install_metadata_commit_restores_source_and_commands(loader, monkeypatch):
    run(loader.install(DEMO, "previous"))
    original = loader.db.set

    def fail(owner, key, value):
        if owner == "uroboros.loader" and key == "pins":
            raise OSError("simulated write failure")
        return original(owner, key, value)

    with monkeypatch.context() as patch:
        patch.setattr(loader.db, "set", fail)
        with pytest.raises(OSError, match="simulated write failure"):
            run(loader.install(DEMO.replace('"hi"', '"hey"'), "new"))

    assert loader.installed() == {"demo": "previous"}
    assert (loader.modules_dir / "demo.py").read_bytes() == DEMO.encode("utf-8")
    assert loader.get_command("hi") is not None and loader.get_command("hey") is None
    run(loader.reload_all())
    assert loader.get_command("hi") is not None and loader.get_command("hey") is None


def test_failed_batch_does_not_run_a_staged_version_outside_the_transaction(loader):
    source = DEMO.replace("self.loaded = True", "self.set('loaded', True)")
    broken = DEMO.replace("self.loaded = True", "raise RuntimeError('boom')")
    with pytest.raises(LoadError, match="boom"):
        run(loader.install_many([(source, "a", None), (broken, "b", None)]))
    assert loader.get_module("demo") is None
    assert loader.db.get("Demo", "loaded") is None
    assert loader.installed() == {}


def test_module_code_errors_are_load_errors(loader):
    with pytest.raises(LoadError, match="Ошибка в коде модуля: NameError"):
        run(loader.install("from uroboros import Module\nundefined_name\nclass X(Module):\n    pass\n", "x"))
    import sys

    assert not [name for name in sys.modules if name.startswith("uroboros.ext.module_")]


def test_stems_do_not_collide(loader):
    run(loader.load_all())
    weather = "from uroboros import Module\nclass Погода(Module):\n    pass\n"
    music = "from uroboros import Module\nclass Музыка(Module):\n    pass\n"
    builtin_like = "from uroboros import Module\nclass Loader_Cmds(Module):\n    pass\n"
    stems = [run(loader.install(src, "x"))[0]._stem for src in (weather, music, builtin_like)]
    assert stems == ["module", "module_2", "loader_cmds_2"]
    assert run(loader.install(weather, "y"))[0]._stem == "module"  # обновление — тот же файл
    run(loader.uninstall("Loader_Cmds"))
    assert loader.get_command("dlm") is not None


def test_unreadable_module_file_does_not_stop_startup(loader, db, tmp_path):
    run(loader.install(DEMO, "a"))
    run(loader.install("from uroboros import Module\nclass Other(Module):\n    pass\n", "b"))
    (tmp_path / "modules" / "demo.py").write_bytes("# \xff\n".encode("cp1251", errors="ignore") + b"\xff\xfe")
    fresh = Loader(None, db, tmp_path / "modules")
    run(fresh.load_all())
    assert fresh.get_module("other") is not None and fresh.get_module("demo") is None


def test_missing_dependency_prevents_running_module_source(builtin_loader):
    source = "# requires: uroboros-test-missing-package==1\nraise AssertionError('module ran')\n"
    with pytest.raises(LoadError, match="uroboros-test-missing-package==1"):
        asyncio.run(builtin_loader.install(source, "file:missing.py", force=True))
