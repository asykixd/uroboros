import zipfile
from importlib import metadata
from pathlib import Path
from types import SimpleNamespace

import pytest

from uroboros import healthcheck, update_dependencies, updater


def test_dependency_snapshot_resolves_installed_transitive_extras(monkeypatch):
    def distribution(name, version, required=()):
        return SimpleNamespace(metadata={"Name": name}, version=version, requires=required)

    versions = {
        "uroboros-userbot": distribution(
            "uroboros-userbot", "1.0", ["http-lib[socks]>=1", 'oldwin; python_version < "3"']
        ),
        "http-lib": distribution("Http_Lib", "1.2", ['socks-lib; extra == "socks"', "common"]),
        "socks-lib": distribution("socks-lib", "4.0"),
        "common": distribution("Common", "2.0"),
    }
    monkeypatch.setattr(update_dependencies.metadata, "distribution", versions.__getitem__)
    assert update_dependencies.installed() == {"http-lib": "1.2", "socks-lib": "4.0", "common": "2.0"}


def test_dependency_wheels_are_local_and_validated_before_rollback(tmp_path, monkeypatch):
    names = ["example_http-1.2-py3-none-any.whl", "common-2.0-py3-none-any.whl"]
    monkeypatch.setattr(update_dependencies, "installed", lambda: {"example-http": "1.2", "common": "2.0"})
    distributions = {}
    for name, version in [("example-http", "1.2"), ("common", "2.0")]:
        package = name.replace("-", "_")
        site = tmp_path / "installed"
        info = site / f"{package}-{version}.dist-info"
        info.mkdir(parents=True)
        (site / f"{package}.py").write_bytes(b"value = 42\n")
        (info / "METADATA").write_text(f"Metadata-Version: 2.1\nName: {name}\nVersion: {version}\n", "ascii")
        (info / "WHEEL").write_text("Wheel-Version: 1.0\nRoot-Is-Purelib: true\nTag: py3-none-any\n", "ascii")
        (info / "RECORD").write_text(
            f"{package}.py,,\n{info.name}/METADATA,,\n{info.name}/WHEEL,,\n{info.name}/RECORD,,\n", "ascii"
        )
        distributions[name] = metadata.PathDistribution(info)
    monkeypatch.setattr(update_dependencies.metadata, "distribution", distributions.__getitem__)

    digest = update_dependencies.prepare(tmp_path)
    target = updater.Rollback("git", "a" * 40, dependencies=digest)
    monkeypatch.setattr(healthcheck, "_git_output", lambda *args: target.ref)
    install, reset = healthcheck.rollback_steps(tmp_path, target)
    assert reset[-3:] == ("reset", "--keep", target.ref)
    assert "--no-index" in install and "--no-deps" in install
    assert sorted(Path(argument).name for argument in install[-2:]) == sorted(names)
    with zipfile.ZipFile(install[-1]) as wheel:
        assert wheel.read("example_http.py") == b"value = 42\n"
        assert b"example_http.py,sha256=" in wheel.read("example_http-1.2.dist-info/RECORD")
    Path(install[-1]).write_bytes(b"tampered")
    with pytest.raises(ValueError, match="Хеш колеса"):
        healthcheck.rollback_steps(tmp_path, target)
    update_dependencies.discard(tmp_path, digest)
    assert not Path(install[-1]).parent.exists()


def test_failed_dependency_snapshot_cannot_return_a_rollback_target(tmp_path, monkeypatch):
    monkeypatch.setattr(update_dependencies, "installed", lambda: {"only-source": "1.2"})
    monkeypatch.setattr(
        update_dependencies.metadata,
        "distribution",
        lambda name: SimpleNamespace(version="1.2", metadata={"Name": name}, files=[]),
    )
    with pytest.raises(ValueError, match="списка файлов"):
        update_dependencies.prepare(tmp_path)
    assert not list((tmp_path / ".service").iterdir())
